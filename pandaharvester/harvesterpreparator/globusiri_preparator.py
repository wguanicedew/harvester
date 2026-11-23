from pandaharvester.harvestercore import core_utils
from pandaharvester.harvestercore.plugin_base import PluginBase
from pandaharvester.harvestermisc import globusiri_utils as gu

# logger
_logger = core_utils.setup_logger("globusiri_preparator")


# preparator using GlobusIRI E2E transfers (Globus Transfer: storage endpoint -> HPC)
class GlobusIriPreparator(PluginBase):
    """Stage a job's input files in to the HPC with a tracked GlobusIRI E2E transfer.

    The input files of a job are written to a bulk manifest (<WORK_DIR>/manifests/<run_id>.txt,
    "SRC DST" lines) that goes in one tracked transfer run (``GlobusIRI.e2e_submit(site,
    "stagein", manifest=...)``; GlobusIRI splits it into Globus tasks of e2e.max_files_per_task).
    Each file is read from its Rucio deterministic path under ``src_path`` (default: the site's
    ``e2e.stagein.src_path``) on ``e2e.stagein.src_endpoint`` and written to its Rucio
    deterministic path under the site's ``e2e.base_path`` (an HPC mount path), which is also the
    path the job gets (resolve_input_paths). The run_id is the transfer ID of the file group.
    Files that already exist on the HPC are skipped by Globus (e2e.sync_level).

    Queue config parameters:
      globusiri_site         site in sites.yaml (required)
      globusiri_work_dir     GlobusIRI WORK_DIR (default: $GLOBUSIRI_WORK_DIR)
      globusiri_config       sites.yaml path (default: as for the submitter)
      globusiri_validate     validate the e2e token in each transfer run (default: false;
                             GlobusIriCredManager validates and refreshes it periodically)
      globusiri_max_attempts transient failures allowed per step (default: GlobusIRI's)
      globusiri_run_id_prefix  run_id = <prefix><harvester_id>-<PandaID>-in-<random> (default: "harvester-")
      src_endpoint           storage endpoint label in e2e.endpoints (default: the site's)
      src_path               storage Rucio base path (default: the site's e2e.stagein.src_path)
      sync_level             Globus sync level (default: e2e.sync_level)
    """

    def __init__(self, **kwarg):
        PluginBase.__init__(self, **kwarg)
        self.globusiri_site = kwarg.get("globusiri_site")
        if not self.globusiri_site:
            raise ValueError("globusiri_site must be specified in globusiri_preparator configuration")
        self.globusiri_work_dir = kwarg.get("globusiri_work_dir")
        self.globusiri_config = kwarg.get("globusiri_config")
        self.globusiri_validate = kwarg.get("globusiri_validate", False)
        self.globusiri_max_attempts = kwarg.get("globusiri_max_attempts")
        self.globusiri_run_id_prefix = kwarg.get("globusiri_run_id_prefix")
        self.src_endpoint = kwarg.get("src_endpoint")
        self.src_path = kwarg.get("src_path")
        self.sync_level = kwarg.get("sync_level")
        gu.import_globusiri()
        self.g = gu.get_globusiri(self.globusiri_work_dir, self.globusiri_config)

    def _hpc_path(self, scope, lfn):
        from globusiri.staging.e2e import rucio_path

        base_path = self.g.site(self.globusiri_site).e2e_base_path
        if not base_path:
            raise ValueError(f"sites.{self.globusiri_site}.e2e.base_path is not set")
        return rucio_path(base_path, scope, lfn)

    def _src_path(self, scope, lfn):
        from globusiri.staging.e2e import rucio_path

        src_path = self.src_path or (self.g.site(self.globusiri_site).stagein or {}).get("src_path")
        if not src_path:
            raise ValueError(f"no src_path in the queue config or sites.{self.globusiri_site}.e2e.stagein")
        return rucio_path(src_path, scope, lfn)

    # trigger preparation
    def trigger_preparation(self, jobspec):
        _, errors = gu.import_globusiri()
        tmpLog = self.make_logger(_logger, f"PandaID={jobspec.PandaID}", method_name="trigger_preparation")
        inFiles = jobspec.get_input_file_attributes(skip_ready=True)
        if not inFiles:
            tmpLog.debug("no input files to stage in")
            return True, ""
        run_id = gu.make_transfer_run_id(jobspec, "stagein", self.globusiri_run_id_prefix)
        lfns, lines = [], []
        try:
            for lfn, attrs in inFiles.items():
                scope = attrs.get("scope")
                if not scope:
                    raise ValueError(f"input file {lfn} has no scope")
                lfns.append(lfn)
                lines.append(f"{self._src_path(scope, lfn)} {self._hpc_path(scope, lfn)}")
            manifest = gu.write_manifest(self.g, run_id, lines)
        except (ValueError, errors.ConfigError) as e:
            tmpLog.error(str(e))
            return False, str(e)
        except OSError as e:
            err = f"failed to write the stage-in manifest: {e}"
            tmpLog.error(err)
            return None, err

        kwargs = {"manifest": manifest, "endpoint": self.src_endpoint, "sync_level": self.sync_level, "run_id": run_id,
                  "validate": bool(self.globusiri_validate)}
        if self.globusiri_max_attempts:
            kwargs["max_attempts"] = int(self.globusiri_max_attempts)
        tmpLog.debug(f"submitting GlobusIRI stage-in run {run_id} for {len(lines)} files with manifest {manifest}")
        try:
            state = self.g.e2e_submit(self.globusiri_site, "stagein", **kwargs)
        except errors.ConfigError as e:
            err = f"GlobusIRI stage-in configuration error: {e}"
            tmpLog.error(err)
            return False, err
        except Exception as e:
            # e.g. the index database is unreachable; harvester retries later
            err = f"GlobusIRI stage-in submission failed: {type(e).__name__}: {e}"
            tmpLog.error(err)
            return None, err

        jobspec.set_groups_to_files({run_id: {"lfns": lfns, "groupStatus": "active"}})
        if state.get("plugin_status") in ("failed", "cancelled"):
            err = f"GlobusIRI stage-in run {run_id} {state.get('status')}: {state.get('message') or state.get('last_error')}"
            tmpLog.error(err)
            jobspec.update_group_status_in_files(run_id, "failed")
            return False, err
        e2e = (state.get("steps") or {}).get("e2e_stagein") or {}
        tmpLog.debug(f"GlobusIRI stage-in run {run_id}: status={state.get('status')} task_ids={e2e.get('task_ids')}")
        return True, ""

    # check status
    def check_stage_in_status(self, jobspec):
        tmpLog = self.make_logger(_logger, f"PandaID={jobspec.PandaID}", method_name="check_stage_in_status")
        groups = jobspec.get_groups_of_input_files(skip_ready=True)
        run_ids = [gid for gid, info in groups.items() if gid and info.get("groupStatus") == "active"]
        if not run_ids:
            if any(info.get("groupStatus") == "failed" for info in groups.values()):
                return False, "GlobusIRI stage-in failed"
            return True, ""
        results = gu.check_transfer_runs(self.g, run_ids, tmpLog)
        diags = []
        failed = False
        pending = False
        for run_id, (code, diag) in results.items():
            if code is True:
                tmpLog.debug(f"GlobusIRI stage-in run {run_id} done")
                jobspec.update_group_status_in_files(run_id, "done")
            elif code is False:
                tmpLog.error(diag)
                jobspec.update_group_status_in_files(run_id, "failed")
                failed = True
                diags.append(diag)
            else:
                tmpLog.debug(diag)
                pending = True
                diags.append(diag)
        if failed:
            return False, "; ".join(diags)
        if pending:
            return None, "; ".join(diags)
        return True, ""

    # resolve input file paths
    def resolve_input_paths(self, jobspec):
        inFiles = jobspec.get_input_file_attributes()
        for lfn, attrs in inFiles.items():
            attrs["path"] = self._hpc_path(attrs["scope"], lfn)
        jobspec.set_input_file_paths(inFiles)
        return True, ""
