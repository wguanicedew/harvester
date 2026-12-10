import os

from pandaharvester.harvesterconfig import harvester_config
from pandaharvester.harvestercore import core_utils
from pandaharvester.harvestercore.plugin_base import PluginBase
from pandaharvester.harvestercore.work_spec import WorkSpec
from pandaharvester.harvestermisc import globusiri_utils as gu

# logger
baseLogger = core_utils.setup_logger("globusiri_submitter")


# submitter using GlobusIRI (IRI API job submission + Globus HTTPS/Transfer for files)
class GlobusIriSubmitter(PluginBase):
    """Submit one GlobusIRI run per worker.

    The job itself (template, resources, staging, site) is described by a GlobusIRI job file
    (``globusiri_job``) and the site's ``job_defaults`` in sites.yaml. This plugin adds the
    per-worker parts on top of it:

    * inputs: pandaJobData.out from the access point, the PanDA token/key and the X509 proxy;
    * template_vars: the harvester placeholders (harvesterID, workerID, pandaQueueName, gtag, ...);
    * resources: nNode, nCorePerNode, nProcessPerNode, duration, remoteQueueName, project,
      constraint when set in the queue config, plus any ``resources`` dict;
    * log and staging.https_stageout.local_dir: GlobusIRI writes the run log and downloads
      stdout/stderr (and, in push mode, the pilot reports) into the worker's log directory
      (<logDir>/<yy-mm-dd_HH>/<workerID>, served under logBaseURL), or into the access point
      without logDir;
    * any ``globusiri_set`` (["key=value", ...]) and ``globusiri_overrides`` (nested dict).

    Two modes (``submit_mode``; default: push if the worker has jobs, else pull):

    * pull: the job script starts pilots that get their jobs from PanDA
      (examples/hpc/*/globusiri/*_pull_job.yaml).
    * push: harvester has the jobs (mapType OneToOne or ManyToOne) and their inputs were staged
      in by the preparator (GlobusIriPreparator). For each job, the HPCJobs.json and
      PoolFileCatalog_H.xml written by the messenger and an "LFN PATH" list of its staged-in
      input files go into the GlobusIRI input archive as <PandaID>/..., with globusiri_jobs.txt
      listing the PandaIDs. The job script (*_push_job.yaml) extracts the archive and gives the
      jobs to the ranks; each rank runs the pilot in push mode in <run dir>/<PandaID> and packs
      the pilot's files for harvester into outputs/<PandaID>_report.tar.gz. With GlobusIRI's
      archive_outputs (set by this plugin; the job script reads it as {archiveOutputs} and the
      files as {outputFiles}), the job script packs all the reports into one
      globusiri_outputs.tar.gz when it exits, which GlobusIRI downloads after the job and extracts
      (globusiri_set ["archive_outputs=false"] downloads each report on its own instead; needs a
      GlobusIRI version with archive_outputs). GlobusIriMonitor extracts them into the jobs' access points, and
      GlobusIriStager stages the outputs out from the HPC. One job per rank: the number of jobs
      in the worker must equal nNode * nProcessPerNode (set nJobsPerWorker accordingly), or the
      submission fails.

    Queue config parameters:
      globusiri_job          job file name/path (required; looked up in <WORK_DIR>/jobs/)
      globusiri_site         site in sites.yaml (default: the job file's site)
      globusiri_work_dir     GlobusIRI WORK_DIR (default: $GLOBUSIRI_WORK_DIR)
      globusiri_config       sites.yaml path (default: $GLOBUSIRI_CONFIG, else
                             <harvester config dir>/globusiri_sites.yaml, else <WORK_DIR>/config/sites.yaml)
      globusiri_validate     validate tokens in each run (default: false; GlobusIriCredManager
                             validates and refreshes them periodically)
      globusiri_max_attempts transient failures allowed per step (default: GlobusIRI's)
      globusiri_run_id_prefix  run_id = <prefix><harvester_id>-<workerID> (default: "harvester-")
      e2e_base_path          HPC Rucio base path, given to the job script as the template var
                             {e2eBasePath} (push mode: the ranks link the outputs there for
                             GlobusIriStager). Default: the queue's stager e2e_base_path, else "".
    """

    def __init__(self, **kwarg):
        self.uploadLog = False
        self.logBaseURL = None
        self.logDir = None
        PluginBase.__init__(self, **kwarg)

        self.globusiri_job = kwarg.get("globusiri_job")
        if not self.globusiri_job:
            raise ValueError("globusiri_job must be specified in globusiri_submitter configuration")
        self.globusiri_site = kwarg.get("globusiri_site")
        self.globusiri_work_dir = kwarg.get("globusiri_work_dir")
        self.globusiri_config = kwarg.get("globusiri_config")
        self.globusiri_validate = kwarg.get("globusiri_validate", False)
        self.globusiri_max_attempts = kwarg.get("globusiri_max_attempts")
        self.globusiri_run_id_prefix = kwarg.get("globusiri_run_id_prefix")
        globusiri_set = kwarg.get("globusiri_set") or []
        if isinstance(globusiri_set, str):
            globusiri_set = [globusiri_set]
        self.globusiri_set = list(globusiri_set)
        self.globusiri_overrides = kwarg.get("globusiri_overrides") or {}
        self.extra_resources = kwarg.get("resources") or {}
        self.extra_template_vars = kwarg.get("template_vars") or {}

        self.pandaTokenFilename = kwarg.get("pandaTokenFilename", None)
        self.pandaTokenDir = kwarg.get("pandaTokenDir", None)
        self.pandaTokenKeyPath = kwarg.get("pandaTokenKeyPath", None)
        self.pandaAuthOrigin = kwarg.get("pandaAuthOrigin", None)
        self.x509UserProxy = kwarg.get("x509UserProxy", os.getenv("X509_USER_PROXY"))
        self.remoteQueueName = kwarg.get("remoteQueueName", None)
        self.duration = kwarg.get("duration", None)
        self.submit_mode = (kwarg.get("submit_mode") or "").lower() or None
        self.e2e_base_path = kwarg.get("e2e_base_path")
        if self.submit_mode not in (None, "pull", "push"):
            raise ValueError(f"Unsupported submit_mode '{self.submit_mode}'; must be 'pull' or 'push'")
        payload_interaction = getattr(harvester_config, "payload_interaction", None)
        self.job_spec_file = getattr(payload_interaction, "jobSpecFile", "HPCJobs.json")
        self.pfc_file = getattr(payload_interaction, "xmlPoolCatalogFile", "PoolFileCatalog_H.xml")

        if not hasattr(self, "localQueueName"):
            self.localQueueName = "debug"

        # fail at startup, not at the first submission, if globusiri is missing
        gu.import_globusiri()
        self.g = gu.get_globusiri(self.globusiri_work_dir, self.globusiri_config)

    def _resources(self, workspec):
        res = {}
        for key, attr in (("n_node", "nNode"), ("n_core_per_node", "nCorePerNode"), ("n_process_per_node", "nProcessPerNode"),
                          ("project", "project"), ("constraint", "constraint")):
            val = getattr(self, attr, None)
            if val is not None:
                res[key] = val
        if self.remoteQueueName:
            res["queue"] = self.remoteQueueName
        duration = self.duration or workspec.maxWalltime
        if duration:
            res["duration"] = int(duration)
        res.update(self.extra_resources)
        return res

    @staticmethod
    def _set_push_core_counts(workspec, jobspec_list, resources, logger):
        """Push mode: each job runs in one rank with n_core_per_node / n_process_per_node cores (the
        template's ATHENA_PROC_NUMBER), so report that as the job's core count to PanDA (instead of
        the job's own coreCount), and the worker's cores as n_node x n_core_per_node."""
        try:
            n_node = int(resources.get("n_node") or 1)
            n_core_per_node = int(resources["n_core_per_node"])
            n_process_per_node = int(resources.get("n_process_per_node") or 1)
        except (KeyError, TypeError, ValueError):
            logger.debug(f"core counts not changed: resources {resources} have no n_core_per_node")
            return
        cores_per_job = max(1, n_core_per_node // max(1, n_process_per_node))
        workspec.nCore = n_node * n_core_per_node
        for jobspec in jobspec_list:
            jobspec.nCore = cores_per_job
        logger.debug(f"core counts: worker nCore={workspec.nCore}, each job nCore={cores_per_job} "
                     f"(n_node={n_node} n_core_per_node={n_core_per_node} n_process_per_node={n_process_per_node})")

    def _inputs(self, workspec):
        token_file = None
        if self.pandaTokenDir and self.pandaTokenFilename:
            token_file = os.path.join(self.pandaTokenDir, self.pandaTokenFilename)
        inputs = {
            "pandaTokenFilename": token_file,
            "pandaTokenKeyPath": self.pandaTokenKeyPath,
            "x509UserProxy": self.x509UserProxy,
            "pandaJobData.out": os.path.join(workspec.accessPoint, "pandaJobData.out") if workspec.accessPoint else None,
        }
        # GlobusIRI skips inputs whose local file does not exist; leave unset ones to the job file
        return {k: v for k, v in inputs.items() if v}

    def _template_vars(self, workspec, log_sub_dir, gtag):
        tv = {
            "harvesterID": harvester_config.master.harvester_id,
            "workerID": workspec.workerID,
            "computingSite": workspec.computingSite,
            "pandaQueueName": self.queueName,
            "localQueueName": self.localQueueName,
            "accessPoint": workspec.accessPoint,
            "logDir": self.logDir,
            "logSubDir": log_sub_dir,
            "gtag": gtag,
            "jobType": workspec.jobType,
            "prodSourceLabel": workspec.jobType,
            "pilotType": workspec.pilotType,
            "mapType": workspec.mapType,
        }
        for k in ["tokenDir", "tokenName", "submitMode"]:
            if hasattr(self, k):
                tv[k] = getattr(self, k)
        tv["e2eBasePath"] = self._e2e_base_path()
        tv = {k: ("" if v is None else v) for k, v in tv.items()}
        tv.update(self.extra_template_vars)
        return tv

    def _e2e_base_path(self):
        """e2e_base_path of this plugin's config, else of the queue's stager, else None."""
        if self.e2e_base_path:
            return self.e2e_base_path
        try:
            from pandaharvester.harvestercore.queue_config_mapper import QueueConfigMapper

            queue_config = QueueConfigMapper().get_queue(self.queueName)
            stager = getattr(queue_config, "stager", None) or {}
            return stager.get("e2e_base_path")
        except Exception as e:
            baseLogger.warning(f"cannot read e2e_base_path from the stager config of {getattr(self, 'queueName', None)}: {e}")
            return None

    def _push_overrides(self, workspec, jobspec_list):
        """Inputs and downloads of a push-mode worker. Returns (overrides, {PandaID: local access point})."""
        ap = workspec.get_access_point()
        inputs, report_files, push_jobs = {}, [], {}
        for jobspec in jobspec_list:
            pid = str(jobspec.PandaID)
            job_ap = os.path.join(ap, pid) if workspec.mapType == WorkSpec.MT_MultiJobs else ap
            job_spec_path = os.path.join(job_ap, self.job_spec_file)
            if not os.path.isfile(job_spec_path):
                raise RuntimeError(f"job spec file {job_spec_path} of PandaID={pid} not found; was feed_jobs done?")
            inputs[f"{pid}/{self.job_spec_file}"] = job_spec_path
            pfc_path = os.path.join(job_ap, self.pfc_file)
            if os.path.isfile(pfc_path):
                inputs[f"{pid}/{self.pfc_file}"] = pfc_path
            # the staged-in input files (HPC paths set by the preparator's resolve_input_paths)
            links_path = os.path.join(job_ap, gu.PUSH_INPUT_LINKS_FILE)
            with open(links_path, "w") as f:
                for fileSpec in jobspec.inFiles:
                    if fileSpec.path:
                        f.write(f"{fileSpec.lfn} {fileSpec.path}\n")
            inputs[f"{pid}/{gu.PUSH_INPUT_LINKS_FILE}"] = links_path
            report_files.append(f"{gu.PUSH_REPORT_DIR}/{pid}{gu.PUSH_REPORT_SUFFIX}")
            push_jobs[pid] = job_ap
        jobs_path = os.path.join(ap, gu.PUSH_JOBS_FILE)
        with open(jobs_path, "w") as f:
            f.write("".join(f"{pid}\n" for pid in push_jobs))
        inputs[gu.PUSH_JOBS_FILE] = jobs_path
        overrides = {
            "inputs": inputs,
            "archive_inputs": True,
            # the job packs the reports into one globusiri_outputs.tar.gz when it exits; GlobusIRI
            # downloads it and extracts <PandaID>_report.tar.gz into the download directory
            "archive_outputs": True,
            "staging": {"https_stageout": {"files": report_files}},
            "template_vars": {"submitMode": "PUSH", "jobsFile": gu.PUSH_JOBS_FILE, "nJobs": len(push_jobs)},
        }
        return overrides, push_jobs

    @staticmethod
    def _check_push_job_count(resources, n_jobs):
        """In push mode each rank runs one job: the number of jobs must equal n_node * n_process_per_node."""
        try:
            n_node = int(resources["n_node"])
            n_process_per_node = int(resources["n_process_per_node"])
        except (KeyError, TypeError, ValueError):
            return False, (
                "push mode needs nNode and nProcessPerNode in the queue config (or resources.n_node and "
                f"resources.n_process_per_node in resources/globusiri_overrides) to check the number of jobs; got {resources}"
            )
        n_processes = n_node * n_process_per_node
        if n_jobs != n_processes:
            return False, (
                f"push mode: the worker has {n_jobs} jobs but nNode * nProcessPerNode = {n_node} * {n_process_per_node} = {n_processes}; "
                "set nJobsPerWorker in the workerMaker to nNode * nProcessPerNode"
            )
        return True, ""

    def _log_url(self, path):
        return self.logBaseURL + path.replace(self.logDir, "", 1)

    def submit_workers(self, workspec_list):
        _, errors = gu.import_globusiri()
        retList = []
        for workSpec in workspec_list:
            tmpLog = self.make_logger(baseLogger, f"workerID={workSpec.workerID}", method_name="submit_workers")
            run_id = gu.make_run_id(workSpec, self.globusiri_run_id_prefix)

            # the worker's directory for GlobusIRI's run log and downloads: its log directory,
            # served under logBaseURL, or else its access point
            worker_dir = None
            gtag = "unknown"
            log_sub_dir = ""
            if self.logDir:
                log_sub_dir = os.path.join(self.logDir, core_utils.naive_utcnow().strftime("%y-%m-%d_%H"))
                worker_dir = os.path.join(log_sub_dir, str(workSpec.workerID))
                os.makedirs(worker_dir, exist_ok=True)
                os.chmod(worker_dir, 0o755)
            elif workSpec.get_access_point():
                worker_dir = workSpec.get_access_point()
                os.makedirs(worker_dir, exist_ok=True)
            # the worker's logs: <run_id>.out, <run_id>.err and <run_id>.log (GlobusIRI's run log, written
            # there directly). GlobusIRI downloads stdout/stderr named after the remote files,
            # <run_id>_std{out,err}.txt; the monitor renames them when the worker ends
            local_stdout = os.path.join(worker_dir, f"{run_id}.out") if worker_dir else None
            local_stderr = os.path.join(worker_dir, f"{run_id}.err") if worker_dir else None
            local_runlog = os.path.join(worker_dir, f"{run_id}.log") if worker_dir else None
            if self.logDir and self.logBaseURL:
                gtag = self._log_url(local_stdout)

            overrides = {
                "resources": self._resources(workSpec),
                "inputs": self._inputs(workSpec),
                "template_vars": self._template_vars(workSpec, log_sub_dir, gtag),
            }
            if worker_dir:
                overrides["log"] = local_runlog
                overrides["staging"] = {"https_stageout": {"local_dir": worker_dir}}
            if self.pandaAuthOrigin:
                overrides["panda_auth_origin"] = self.pandaAuthOrigin
            from globusiri.jobfile import deep_merge

            jobspec_list = workSpec.get_jobspec_list() or []
            push_jobs = None
            if self.submit_mode == "push" or (self.submit_mode is None and jobspec_list):
                if not jobspec_list:
                    err = "submit_mode is push but the worker has no jobs"
                    tmpLog.error(err)
                    retList.append((False, err))
                    continue
                try:
                    push_overrides, push_jobs = self._push_overrides(workSpec, jobspec_list)
                except Exception as e:
                    err = f"failed to prepare push-mode inputs: {e}"
                    tmpLog.error(err)
                    retList.append((False, err))
                    continue
                overrides = deep_merge(overrides, push_overrides)
                tmpLog.debug(f"push mode with {len(push_jobs)} jobs: {list(push_jobs)}")
            else:
                overrides["template_vars"]["submitMode"] = "PULL"
            overrides = deep_merge(overrides, self.globusiri_overrides)
            if push_jobs is not None:
                ok, err = self._check_push_job_count(overrides.get("resources") or {}, len(push_jobs))
                if not ok:
                    tmpLog.error(err)
                    retList.append((False, err))
                    continue
                self._set_push_core_counts(workSpec, jobspec_list, overrides.get("resources") or {}, tmpLog)

            kwargs = {"set": self.globusiri_set, "overrides": overrides, "run_id": run_id, "validate": bool(self.globusiri_validate)}
            if self.globusiri_max_attempts:
                kwargs["max_attempts"] = int(self.globusiri_max_attempts)
            tmpLog.debug(f"submitting GlobusIRI run {run_id} with job {self.globusiri_job} at site {self.globusiri_site}")
            try:
                state = self.g.submit(self.globusiri_job, self.globusiri_site, **kwargs)
            except errors.GlobusIriError as e:
                err = f"GlobusIRI submission failed: {e}"
                tmpLog.error(err)
                retList.append((False, err))
                continue
            except Exception as e:
                err = f"GlobusIRI submission failed with unexpected error: {type(e).__name__}: {e}"
                tmpLog.error(err)
                retList.append((False, err))
                continue

            status = state.get("status")
            plugin_status = state.get("plugin_status")
            iri_job_id = ((state.get("steps") or {}).get("submit") or {}).get("job_id")
            tmpLog.debug(f"GlobusIRI run {run_id}: status={status} plugin_status={plugin_status} " f"step={state.get('current_step')} iri_job_id={iri_job_id}")
            # the first pass stops at a step that failed with a transient error (retried by the monitor)
            last_error = state.get("last_error")
            if last_error:
                tmpLog.warning(
                    f"GlobusIRI run {run_id} step {last_error.get('step')} attempt {last_error.get('attempt')} failed, "
                    f"will retry: {last_error.get('error')}"
                )

            attrs = {gu.RUN_ID_ATTR: run_id, gu.SITE_ATTR: state.get("site")}
            if push_jobs:
                attrs[gu.PUSH_JOBS_ATTR] = push_jobs
            if iri_job_id:
                attrs[gu.IRI_JOB_ID_ATTR] = iri_job_id
            if worker_dir:
                attrs.update(
                    {
                        gu.LOCAL_DOWNLOAD_DIR_ATTR: worker_dir,
                        gu.LOCAL_STDOUT_ATTR: local_stdout,
                        gu.LOCAL_STDERR_ATTR: local_stderr,
                        gu.LOCAL_RUNLOG_ATTR: local_runlog,
                    }
                )
            workSpec.set_work_attributes(attrs)
            workSpec.batchID = run_id

            run_dir = self.g.config.paths.run_dir(run_id)
            if worker_dir:
                # the rendered job script <run_id>.sh, next to <run_id>.out/.err/.log, and the
                # "jdl" link <run_id>.jdl -> <run_id>.sh (relative, so the directory can move)
                local_batch = os.path.join(worker_dir, f"{run_id}.sh")
                local_jdl = os.path.join(worker_dir, f"{run_id}.jdl")
                has_batch = gu.copy_file(str(run_dir / "executable_batch"), local_batch, tmpLog)
                if has_batch:
                    try:
                        if os.path.lexists(local_jdl):
                            os.remove(local_jdl)
                        os.symlink(os.path.basename(local_batch), local_jdl)
                    except OSError as e:
                        tmpLog.warning(f"failed to link {local_jdl} to {local_batch}: {e}")
                        local_jdl = local_batch
                # the run's resolved job file and its state (refreshed by the monitor), as
                # <run_id>.job.yaml and <run_id>.state.json
                gu.copy_run_files(run_dir, worker_dir, run_id, tmpLog, job=True)
                gu.make_readable(local_runlog)
                if self.logDir and self.logBaseURL:
                    workSpec.set_log_file("stdout", self._log_url(local_stdout))
                    workSpec.set_log_file("stderr", self._log_url(local_stderr))
                    workSpec.set_log_file("batchlog", self._log_url(local_runlog))
                    if has_batch:
                        workSpec.set_log_file("jdl", self._log_url(local_jdl))

            tmpLog.debug(
                f"GlobusIRI run {run_id} job file: {run_dir / 'job.yaml'}"
                + (f" (copy: {os.path.join(worker_dir, run_id + '.job.yaml')})" if worker_dir else "")
            )

            if plugin_status == "failed":
                # e.g. token validation or upload failed; the run is kept for debugging
                err = f"GlobusIRI run {run_id} failed at submission: {state.get('message') or state.get('last_error')}"
                tmpLog.error(err)
                retList.append((False, err))
                continue

            tmpLog.debug(f"Assigned batchID: {run_id}")
            retList.append((True, ""))
        return retList
