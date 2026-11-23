from pandaharvester.harvestercore import core_utils
from pandaharvester.harvestermisc import globusiri_utils as gu

from .base_stager import BaseStager

# logger
_logger = core_utils.setup_logger("globusiri_stager")


# stager using GlobusIRI E2E transfers (Globus Transfer: HPC -> storage endpoint)
class GlobusIriStager(BaseStager):
    """Stage a job's output files out of the HPC with a tracked GlobusIRI E2E transfer.

    The output files of a job are written to a bulk manifest (<WORK_DIR>/manifests/<run_id>.txt,
    "SRC DST SCOPE:NAME" lines) that goes in one tracked transfer run (``GlobusIRI.e2e_submit(site,
    "stageout", manifest=...)``): each file is read from its FileSpec.path (an HPC mount path, optionally
    translated with ``path_map``) and written to its Rucio deterministic path under
    ``dst_path`` (default: the site's ``e2e.stageout.dst_path``) on ``e2e.stageout.dst_endpoint``.
    The run_id is the transfer ID of the file group.

    Queue config parameters:
      globusiri_site         site in sites.yaml (required)
      globusiri_work_dir     GlobusIRI WORK_DIR (default: $GLOBUSIRI_WORK_DIR)
      globusiri_config       sites.yaml path (default: as for the submitter)
      globusiri_validate     validate the e2e token in each transfer run (default: false;
                             GlobusIriCredManager validates and refreshes it periodically)
      globusiri_max_attempts transient failures allowed per step (default: GlobusIRI's)
      globusiri_run_id_prefix  run_id = <prefix><harvester_id>-<PandaID>-out-<random> (default: "harvester-")
      dst_endpoint           storage endpoint label in e2e.endpoints (default: the site's)
      dst_path               storage Rucio base path (default: the site's e2e.stageout.dst_path)
      sync_level             Globus sync level (default: e2e.sync_level)
      path_map               {prefix in FileSpec.path: HPC mount prefix}, if harvester sees the
                             output files under a different path than the HPC does
    """

    def __init__(self, **kwarg):
        BaseStager.__init__(self, **kwarg)
        self.globusiri_site = kwarg.get("globusiri_site")
        if not self.globusiri_site:
            raise ValueError("globusiri_site must be specified in globusiri_stager configuration")
        self.globusiri_work_dir = kwarg.get("globusiri_work_dir")
        self.globusiri_config = kwarg.get("globusiri_config")
        self.globusiri_validate = kwarg.get("globusiri_validate", False)
        self.globusiri_max_attempts = kwarg.get("globusiri_max_attempts")
        self.globusiri_run_id_prefix = kwarg.get("globusiri_run_id_prefix")
        self.dst_endpoint = kwarg.get("dst_endpoint")
        self.dst_path = kwarg.get("dst_path")
        self.sync_level = kwarg.get("sync_level")
        self.path_map = kwarg.get("path_map") or {}
        gu.import_globusiri()
        self.g = gu.get_globusiri(self.globusiri_work_dir, self.globusiri_config)

    def _hpc_path(self, path):
        for prefix, hpc_prefix in sorted(self.path_map.items(), key=lambda kv: -len(kv[0])):
            if path == prefix or path.startswith(prefix.rstrip("/") + "/"):
                return hpc_prefix.rstrip("/") + path[len(prefix.rstrip("/")):]
        return path

    def _set_status(self, jobspec, run_id, status):
        for fileSpec in jobspec.get_output_file_specs(skip_done=True):
            if fileSpec.groupID == run_id:
                fileSpec.status = status

    # trigger stage out
    def trigger_stage_out(self, jobspec):
        _, errors = gu.import_globusiri()
        tmpLog = self.make_logger(_logger, f"PandaID={jobspec.PandaID}", method_name="trigger_stage_out")
        dst_path = self.dst_path or (self.g.site(self.globusiri_site).stageout or {}).get("dst_path")
        if not dst_path:
            err = f"no dst_path in the queue config or sites.{self.globusiri_site}.e2e.stageout"
            tmpLog.error(err)
            return False, err

        lfns, lines = [], []
        for fileSpec in jobspec.get_output_file_specs(skip_done=True):
            # already in a transfer that is still being checked
            if fileSpec.groupID and fileSpec.groupStatus == "active":
                continue
            if not fileSpec.path:
                err = f"output file {fileSpec.lfn} has no path"
                tmpLog.error(err)
                return False, err
            if not fileSpec.scope:
                err = f"output file {fileSpec.lfn} has no scope"
                tmpLog.error(err)
                return False, err
            lfns.append(fileSpec.lfn)
            src = self._hpc_path(fileSpec.path)
            if any(c.isspace() for c in src + fileSpec.lfn + fileSpec.scope):
                err = f"output file {fileSpec.lfn} has whitespace in its path, scope or name: {src}"
                tmpLog.error(err)
                return False, err
            lines.append(f"{src} {dst_path} {fileSpec.scope}:{fileSpec.lfn}")
        if not lines:
            tmpLog.debug("no output files to stage out")
            return True, ""

        run_id = gu.make_transfer_run_id(jobspec, "stageout", self.globusiri_run_id_prefix)
        try:
            manifest = gu.write_manifest(self.g, run_id, lines)
        except OSError as e:
            err = f"failed to write the stage-out manifest: {e}"
            tmpLog.error(err)
            return None, err
        kwargs = {"manifest": manifest, "endpoint": self.dst_endpoint, "sync_level": self.sync_level, "run_id": run_id,
                  "validate": bool(self.globusiri_validate)}
        if self.globusiri_max_attempts:
            kwargs["max_attempts"] = int(self.globusiri_max_attempts)
        tmpLog.debug(f"submitting GlobusIRI stage-out run {run_id} for {len(lines)} files with manifest {manifest}")
        try:
            state = self.g.e2e_submit(self.globusiri_site, "stageout", **kwargs)
        except errors.ConfigError as e:
            err = f"GlobusIRI stage-out configuration error: {e}"
            tmpLog.error(err)
            return False, err
        except Exception as e:
            err = f"GlobusIRI stage-out submission failed: {type(e).__name__}: {e}"
            tmpLog.error(err)
            return None, err

        jobspec.set_groups_to_files({run_id: {"lfns": lfns, "groupStatus": "active"}})
        if state.get("plugin_status") in ("failed", "cancelled"):
            err = f"GlobusIRI stage-out run {run_id} {state.get('status')}: {state.get('message') or state.get('last_error')}"
            tmpLog.error(err)
            jobspec.update_group_status_in_files(run_id, "failed")
            self._set_status(jobspec, run_id, "failed")
            return False, err
        e2e = (state.get("steps") or {}).get("e2e_stageout") or {}
        tmpLog.debug(f"GlobusIRI stage-out run {run_id}: status={state.get('status')} task_ids={e2e.get('task_ids')}")
        return True, ""

    # check stage out status
    def check_stage_out_status(self, jobspec):
        tmpLog = self.make_logger(_logger, f"PandaID={jobspec.PandaID}", method_name="check_stage_out_status")
        run_ids = sorted({f.groupID for f in jobspec.get_output_file_specs(skip_done=True) if f.groupID and f.groupStatus == "active"})
        if not run_ids:
            return True, ""
        results = gu.check_transfer_runs(self.g, run_ids, tmpLog)
        diags = []
        failed = False
        pending = False
        for run_id, (code, diag) in results.items():
            if code is True:
                tmpLog.debug(f"GlobusIRI stage-out run {run_id} done")
                jobspec.update_group_status_in_files(run_id, "done")
                self._set_status(jobspec, run_id, "finished")
            elif code is False:
                tmpLog.error(diag)
                jobspec.update_group_status_in_files(run_id, "failed")
                self._set_status(jobspec, run_id, "failed")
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

    # zip output files
    def zip_output(self, jobspec):
        tmpLog = self.make_logger(_logger, f"PandaID={jobspec.PandaID}", method_name="zip_output")
        return self.simple_zip_output(jobspec, tmpLog)
