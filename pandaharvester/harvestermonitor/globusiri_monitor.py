import json
import os
import tarfile

from pandaharvester.harvesterconfig import harvester_config
from pandaharvester.harvestercore import core_utils
from pandaharvester.harvestercore.plugin_base import PluginBase
from pandaharvester.harvestercore.work_spec import WorkSpec
from pandaharvester.harvestermisc import globusiri_utils as gu

# logger
baseLogger = core_utils.setup_logger("globusiri_monitor")

# GlobusIRI plugin_status uses the same strings as WorkSpec.ST_*
_STATUS_MAP = {
    "submitted": WorkSpec.ST_submitted,
    "running": WorkSpec.ST_running,
    "finished": WorkSpec.ST_finished,
    "failed": WorkSpec.ST_failed,
    "cancelled": WorkSpec.ST_cancelled,
}
_TERMINAL_STATUSES = (WorkSpec.ST_finished, WorkSpec.ST_failed, WorkSpec.ST_cancelled)
# pilot error code (GENERALERROR) for a job whose pilot left no final status
_NO_FINAL_STATUS_ERROR_CODE = 1008


# monitor using GlobusIRI
class GlobusIriMonitor(PluginBase):
    """Check GlobusIRI runs created by GlobusIriSubmitter.

    Each check_workers call is one non-blocking GlobusIRI monitor pass over the workers' runs:
    it checks the current step of each run (Globus transfer, IRI job) and starts the next one
    (upload, submit, stdout/stderr download, e2e stage-out, cleanup). A worker is finished only
    when its whole workflow is done. The downloaded stdout/stderr and the run's GlobusIRI log
    are written by GlobusIRI into the worker's directory set by the submitter (its log directory,
    served under logBaseURL); the monitor makes them readable (GlobusIRI creates the run log 0600).
    In push mode, the job packs its outputs directory into globusiri_outputs.tar.gz (with
    archive_outputs); the monitor extracts each job's <PandaID>_report.tar.gz from it (if GlobusIRI
    did not), extracts that into <download dir>/<PandaID>/ and links its files into the job's
    access point, so the messenger finds the pilot's worker_attributes.json, jobReport.json and
    event_status.dump.json (whose output paths are on the HPC, for GlobusIriStager).

    Harvester's core then reads them in the same cycle (SharedFileMessenger): the job gets the
    pilot's jobStatus (finished/failed) from worker_attributes.json, with subStatus to_transfer,
    and its outputs from event_status.dump.json; PanDA sees it as transferring while
    GlobusIriStager stages the outputs out, and gets the final status, with jobReport.json as
    metadata and the output file report, once the stage-out is done. A job whose pilot left no
    final jobStatus (no report, or the pilot was killed) would otherwise take the worker's
    status (finished), so the monitor writes jobStatus failed into its worker_attributes.json.

    Push mode heartbeat: the IRI job state (from GlobusIRI's monitor pass) gives the worker its
    status, and all the PanDA jobs of the worker take it (running while the IRI job runs);
    harvester's propagator sends it to PanDA as the jobs' heartbeat. The pilots' files are not
    downloaded for that.

    Queue config parameters: globusiri_work_dir, globusiri_config (as for the submitter).
    The monitor never validates tokens (GlobusIriCredManager does).
    """

    def __init__(self, **kwarg):
        PluginBase.__init__(self, **kwarg)
        self.globusiri_work_dir = kwarg.get("globusiri_work_dir")
        self.globusiri_config = kwarg.get("globusiri_config")
        gu.import_globusiri()
        self.g = gu.get_globusiri(self.globusiri_work_dir, self.globusiri_config)

    @staticmethod
    def _attrs_file_name():
        return getattr(getattr(harvester_config, "payload_interaction", None), "workerAttributesFile", None) or "worker_attributes.json"

    @staticmethod
    def _write_json(path, data):
        tmp = path + ".globusiri.tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)

    def _download_dirs(self, workspec, run_id):
        """Where the run's downloads may be: the worker's directory (staging.https_stageout.local_dir
        set by the submitter), then the run directory (runs submitted without it, or a GlobusIRI
        version that does not know local_dir)."""
        dirs = []
        local_dir = (workspec.workAttributes or {}).get(gu.LOCAL_DOWNLOAD_DIR_ATTR)
        if local_dir:
            dirs.append(local_dir)
        dirs.append(str(self.g.config.paths.run_dir(run_id)))
        return dirs

    def _check_logs(self, workspec, run_id, state, logger):
        """GlobusIRI writes the run log and downloads stdout/stderr into the worker's directory
        directly; make them readable for the web server, or copy them there if they went to the
        run directory."""
        attrs = workspec.workAttributes or {}
        # keep <run_id>.state.json in the worker's directory up to date (and <run_id>.job.yaml,
        # for workers submitted before the submitter copied it)
        worker_dir = attrs.get(gu.LOCAL_DOWNLOAD_DIR_ATTR)
        if worker_dir:
            has_job = os.path.isfile(os.path.join(worker_dir, f"{run_id}.job.yaml"))
            gu.copy_run_files(self.g.config.paths.run_dir(run_id), worker_dir, run_id, logger, job=not has_job)
        runlog = attrs.get(gu.LOCAL_RUNLOG_ATTR)
        if runlog and os.path.isfile(runlog):
            gu.make_readable(runlog)
        elif runlog:
            gu.copy_file(str(self.g.config.paths.run_dir(run_id) / "globusiri.log"), runlog, logger)
        if workspec.status not in _TERMINAL_STATUSES:
            return
        # the https_stageout step downloads stdout/stderr named after the remote files
        # (<run_id>_std{out,err}.txt); give them the worker's names (<run_id>.out/.err): renamed in
        # the worker's directory, copied from the run directory
        sub = ((state.get("steps") or {}).get("upload") or {}).get("submission") or {}
        for remote_key, attr in (("stdout_path", gu.LOCAL_STDOUT_ATTR), ("stderr_path", gu.LOCAL_STDERR_ATTR)):
            remote, local = sub.get(remote_key), attrs.get(attr)
            if not remote or not local:
                continue
            if os.path.exists(local):
                gu.make_readable(local)
                continue
            for d in self._download_dirs(workspec, run_id):
                src = os.path.join(d, os.path.basename(remote))
                if src == local or not os.path.isfile(src):
                    continue
                if os.path.dirname(src) == os.path.dirname(local):
                    try:
                        os.replace(src, local)
                        gu.make_readable(local)
                        logger.debug(f"renamed {src} to {local}")
                        break
                    except OSError as e:
                        logger.warning(f"failed to rename {src} to {local}: {e}")
                if gu.copy_file(src, local, logger):
                    logger.debug(f"copied {src} to {local}")
                    break

    def _log_locations(self, workspec, run_id, state, logger):
        """Log where the worker's stdout, stderr and GlobusIRI run log are: the local file (and
        whether it is there), its URL (logBaseURL, set by the submitter), and the remote path."""
        attrs = workspec.workAttributes or {}
        sub = ((state.get("steps") or {}).get("upload") or {}).get("submission") or {}
        parts = []
        for name, local_attr, url_key, remote_key in (
            ("stdout", gu.LOCAL_STDOUT_ATTR, "stdOut", "stdout_path"),
            ("stderr", gu.LOCAL_STDERR_ATTR, "stdErr", "stderr_path"),
            ("runlog", gu.LOCAL_RUNLOG_ATTR, "batchLog", None),
        ):
            local = attrs.get(local_attr)
            desc = f"{local} ({'ok' if os.path.isfile(local) else 'missing'})" if local else "-"
            if attrs.get(url_key):
                desc += f" url={attrs[url_key]}"
            if remote_key and sub.get(remote_key):
                desc += f" remote={sub[remote_key]}"
            parts.append(f"{name}={desc}")
        parts.append(f"run_dir={self.g.config.paths.run_dir(run_id)}")
        logger.debug(f"GlobusIRI run {run_id} logs: " + " ".join(parts))

    @staticmethod
    def _log_stageout_step(state, logger):
        """Log GlobusIRI's https_stageout step: what it downloaded (or failed to) for each remote
        file, and the files it found missing on the HPC."""
        step = (state.get("steps") or {}).get("https_stageout") or {}
        if not step:
            logger.debug("push reports: GlobusIRI run has no https_stageout step")
            return
        logger.debug(f"push reports: GlobusIRI https_stageout status={step.get('status')}")
        files = step.get("files") or {}
        # With archive_outputs, GlobusIRI downloads only globusiri_outputs.tar.gz and extracts the
        # packed files from it; it records each packed file under its remote path too, so tell
        # those apart from real downloads.
        archive_remote = next((k for k in files if os.path.basename(k) == gu.PUSH_OUTPUT_ARCHIVE), None)
        for remote, result in files.items():
            if remote == archive_remote:
                logger.debug(f"push reports: GlobusIRI downloaded output archive {remote} -> {result}")
            elif archive_remote and remote.endswith(gu.PUSH_REPORT_SUFFIX):
                if str(result).startswith("error"):
                    logger.debug(f"push reports: GlobusIRI could not get {remote} from {gu.PUSH_OUTPUT_ARCHIVE}: {result}")
                else:
                    logger.debug(f"push reports: GlobusIRI extracted {remote} from {gu.PUSH_OUTPUT_ARCHIVE} (not a separate download) -> {result}")
            else:
                logger.debug(f"push reports: GlobusIRI downloaded {remote} -> {result}")
        for remote, why in (step.get("missing") or {}).items():
            logger.warning(f"push reports: GlobusIRI says {remote} does not exist on the HPC: {why}")

    @staticmethod
    def _log_dir_listing(path, logger):
        """Log the report archives (and GlobusIRI's output archive) in a download directory."""
        try:
            entries = sorted(os.listdir(path))
        except OSError as e:
            logger.debug(f"push reports: cannot list {path}: {e}")
            return
        reports = [e for e in entries if e.endswith(gu.PUSH_REPORT_SUFFIX) or e.startswith("globusiri_outputs.tar.gz")]
        logger.debug(f"push reports: {path} holds {len(entries)} entries, report archives: {reports}")

    @staticmethod
    def _log_tar_members(tar_path, logger):
        """Log the members of an archive (name, type, size)."""
        try:
            members = gu.list_tar_members(tar_path)
            logger.debug(f"push reports: {tar_path} ({os.path.getsize(tar_path)}B) members: {members}")
        except (OSError, tarfile.TarError) as e:
            logger.error(f"push reports: cannot list {tar_path}: {type(e).__name__}: {e}")

    def _extract_output_archive(self, download_dir, logger):
        """The run's output archive (globusiri_outputs.tar.gz, the job's outputs directory), if it
        was downloaded and left in download_dir: extract the per-job report archives
        (outputs/<PandaID>_report.tar.gz) from it into download_dir."""
        archive = os.path.join(download_dir, gu.PUSH_OUTPUT_ARCHIVE)
        if not os.path.isfile(archive):
            return
        logger.debug(f"push reports: found output archive {archive}, extracting the report archives into {download_dir}")
        self._log_tar_members(archive, logger)
        try:
            gu.extract_push_report_archives(archive, download_dir, logger)
        except (OSError, tarfile.TarError) as e:
            logger.error(f"push reports: failed to extract {archive} into {download_dir}: {type(e).__name__}: {e}")

    def _extract_push_reports(self, workspec, run_id, logger, state=None):
        """Push mode: put each job's pilot files (worker_attributes.json, jobReport.json,
        event_status.dump.json) into its access point, where the messenger reads them after
        this check. The run's output archive (globusiri_outputs.tar.gz) holds one report archive
        per job (outputs/<PandaID>_report.tar.gz): each is extracted into <download dir>/<PandaID>/
        and its files are linked into the job's access point. Returns the PandaIDs whose report is
        missing."""
        push_jobs = (workspec.workAttributes or {}).get(gu.PUSH_JOBS_ATTR) or {}
        download_dirs = self._download_dirs(workspec, run_id)
        logger.debug(f"push reports: PandaIDs {list(push_jobs)}, looking for <PandaID>{gu.PUSH_REPORT_SUFFIX} in {download_dirs}")
        if state is not None:
            self._log_stageout_step(state, logger)
        for d in download_dirs:
            self._extract_output_archive(d, logger)
            self._log_dir_listing(d, logger)
        missing = []
        for pid, job_ap in push_jobs.items():
            marker = os.path.join(job_ap, gu.PUSH_REPORT_EXTRACTED)
            if os.path.exists(marker):
                logger.debug(f"push reports: PandaID={pid}: already extracted into {job_ap} ({marker})")
                continue
            candidates = [os.path.join(d, f"{pid}{gu.PUSH_REPORT_SUFFIX}") for d in download_dirs]
            tar_path = next((p for p in candidates if os.path.isfile(p)), None)
            if tar_path is None:
                logger.warning(f"push reports: PandaID={pid}: no report archive, checked {candidates}")
                missing.append(pid)
                continue
            report_dir = os.path.join(os.path.dirname(tar_path), str(pid))
            logger.debug(f"push reports: PandaID={pid}: found {tar_path}, extracting into {report_dir}")
            self._log_tar_members(tar_path, logger)
            try:
                names = gu.extract_report(tar_path, report_dir, logger)
                logger.debug(f"push reports: PandaID={pid}: extracted {names} from {tar_path} into {report_dir}")
                linked = gu.link_files(report_dir, names, job_ap, logger)
                logger.debug(f"push reports: PandaID={pid}: linked {linked} from {report_dir} into {job_ap}")
                if len(linked) != len(names):
                    raise OSError(f"linked only {linked} of {names} into {job_ap}")
                with open(marker, "w") as f:
                    f.write(" ".join(names) + "\n")
                attrs_file = self._attrs_file_name()
                if attrs_file not in names:
                    logger.warning(f"push reports: PandaID={pid}: {attrs_file} is not among the extracted files {names}")
            except (OSError, tarfile.TarError) as e:
                logger.error(f"push reports: PandaID={pid}: failed to extract {tar_path} into {job_ap}: {type(e).__name__}: {e}")
                missing.append(pid)
        for pid, job_ap in push_jobs.items():
            reason = "no pilot report was returned from the HPC" if pid in missing else None
            self._ensure_final_job_status(pid, job_ap, reason, logger)
        return missing

    def _ensure_final_job_status(self, pid, job_ap, reason, logger):
        """Make sure the job's worker_attributes.json has a final jobStatus (finished or failed):
        if the pilot left none, set jobStatus failed with a pilot error, so that harvester does
        not report the job as finished from the worker's status."""
        path = os.path.join(job_ap, self._attrs_file_name())
        attrs = {}
        if os.path.exists(path):
            try:
                with open(path) as f:
                    attrs = json.load(f)
            except (OSError, ValueError) as e:
                logger.warning(f"PandaID={pid}: cannot read {path}: {e}")
                attrs = {}
            if not isinstance(attrs, dict):
                attrs = {}
        status = attrs.get("jobStatus")
        logger.debug(f"PandaID={pid}: {path} {'exists' if os.path.exists(path) else 'does not exist'}, jobStatus={status}")
        if status in ("finished", "failed"):
            return
        diag = reason or f"the pilot left no final job status (last jobStatus={status})"
        attrs.update({"jobStatus": "failed", "pilotErrorCode": _NO_FINAL_STATUS_ERROR_CODE,
                      "pilotErrorDiag": f"GlobusIRI push mode: {diag}"})
        try:
            os.makedirs(job_ap, exist_ok=True)
            self._write_json(path, attrs)
            logger.warning(f"PandaID={pid}: {diag}; set jobStatus=failed in {path}")
        except OSError as e:
            logger.error(f"PandaID={pid}: failed to write {path}: {e}")

    def check_workers(self, workspec_list):
        _, errors = gu.import_globusiri()
        tmpLog = self.make_logger(baseLogger, method_name="check_workers")

        run_ids = {}
        for workSpec in workspec_list:
            run_id = gu.get_run_id(workSpec)
            if run_id:
                run_ids[workSpec.workerID] = run_id
        try:
            results = self.g.monitor(list(run_ids.values())) if run_ids else {}
        except Exception as e:
            # e.g. the run index is unreachable; try again next cycle
            tmpLog.error(f"GlobusIRI monitor failed: {type(e).__name__}: {e}")
            return False, f"GlobusIRI monitor failed: {e}"

        retList = []
        for workSpec in workspec_list:
            tmpLog = self.make_logger(baseLogger, f"workerID={workSpec.workerID}", method_name="check_workers")
            run_id = run_ids.get(workSpec.workerID)
            if not run_id:
                retList.append((WorkSpec.ST_failed, "no GlobusIRI run_id, worker is not submitted"))
                continue

            r = results.get(run_id)
            if not isinstance(r, dict):
                # busy (another process is advancing it) or a per-run error: keep the current status,
                # unless the run does not exist at all
                try:
                    self.g.run_state(run_id)
                except errors.ConfigError as e:
                    retList.append((WorkSpec.ST_failed, f"GlobusIRI run {run_id} not found: {e}"))
                    continue
                except Exception:
                    pass
                tmpLog.warning(f"GlobusIRI run {run_id}: {r}; keeping status {workSpec.status}")
                retList.append((workSpec.status or WorkSpec.ST_submitted, str(r or "")))
                continue

            plugin_status = r.get("plugin_status")
            newStatus = _STATUS_MAP.get(plugin_status, WorkSpec.ST_failed)
            steps = r.get("steps") or {}
            iri_job_id = (steps.get("submit") or {}).get("job_id")
            mon = steps.get("monitor") or {}
            if iri_job_id:
                workSpec.set_work_attributes({gu.IRI_JOB_ID_ATTR: iri_job_id})
            if mon.get("state"):
                workSpec.nativeStatus = mon.get("state")
            if mon.get("exit_code") is not None:
                workSpec.nativeExitCode = mon.get("exit_code")
            tmpLog.debug(
                f"GlobusIRI run {run_id}: status={r.get('status')} step={r.get('current_step')} iri_job_id={iri_job_id} "
                f"iri_state={mon.get('state')} -> workerStatus {newStatus}"
            )

            # a step that failed with a transient error and is retried on the next passes
            last_error = r.get("last_error")
            if last_error and newStatus not in _TERMINAL_STATUSES:
                tmpLog.warning(
                    f"GlobusIRI run {run_id} step {last_error.get('step')} attempt {last_error.get('attempt')} failed, "
                    f"will retry: {last_error.get('error')}"
                )

            diag = ""
            if newStatus in (WorkSpec.ST_failed, WorkSpec.ST_cancelled):
                diag = str(r.get("message") or r.get("last_error") or r.get("status") or "")
                tmpLog.error(f"GlobusIRI run {run_id} {r.get('status')}: {diag}")
            elif r.get("status") not in (None, "active", "finished"):
                # e.g. download_failed: the job finished but its logs could not be downloaded
                diag = f"GlobusIRI run status {r.get('status')}"

            # copy the logs with the status the worker is about to get
            workSpec.status = newStatus
            self._check_logs(workSpec, run_id, r, tmpLog)
            if newStatus in _TERMINAL_STATUSES:
                self._log_locations(workSpec, run_id, r, tmpLog)
            if newStatus in _TERMINAL_STATUSES and (workSpec.workAttributes or {}).get(gu.PUSH_JOBS_ATTR):
                missing = self._extract_push_reports(workSpec, run_id, tmpLog, state=r)
                if missing:
                    msg = f"no pilot report for PandaIDs {missing}"
                    tmpLog.warning(msg)
                    diag = f"{diag}; {msg}" if diag else msg
            retList.append((newStatus, diag))
        return True, retList
