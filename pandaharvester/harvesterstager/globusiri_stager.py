from pandaharvester.harvestercore import core_utils
from pandaharvester.harvestermisc import globusiri_utils as gu

from .base_stager import BaseStager

# logger
_logger = core_utils.setup_logger("globusiri_stager")


# stager using GlobusIRI E2E transfers (Globus Transfer: HPC -> storage endpoint)
class GlobusIriStager(BaseStager):
    """Stage output files out of the HPC with tracked GlobusIRI E2E transfers, in bulks.

    Bulk transfers: trigger_stage_out puts a job's output files into the queue's pending group
    (groupID globusiri-pending-out-<queue>). check_stage_out_status submits the pending files of
    all jobs of the queue as bulks of at most ``max_files_per_bulk`` files (default 10); a bulk may
    hold files of several jobs. Full bulks are submitted at once, the rest when the oldest pending
    file has waited ``bulk_max_wait`` seconds (default 300). Each bulk is one tracked transfer run
    (``GlobusIRI.e2e_submit(site, "stageout", manifest=...)``) with a manifest
    (<WORK_DIR>/manifests/<run_id>.txt, "SRC DST SCOPE:NAME" lines); its run_id
    (<prefix><harvester_id>-bulk-out-<random>) becomes the files' groupID. If a bulk fails, all its
    files fail.

    Each file is written to its Rucio deterministic path under ``dst_path`` (default: the site's
    ``e2e.stageout.dst_path``) on ``e2e.stageout.dst_endpoint``. It is read from:

    * with ``e2e_base_path`` in the queue config: its Rucio deterministic path under
      ``e2e_base_path`` on the HPC (an HPC mount path), where the job script links each output
      file after the pilot ends (alcf_wrapper-wrapper-3.sh, from output.list);
    * else: its FileSpec.path, the path the pilot reported in event_status.dump.json
      (optionally translated with ``path_map``).

    Queue config parameters:
      globusiri_site         site in sites.yaml (required)
      globusiri_work_dir     GlobusIRI WORK_DIR (default: $GLOBUSIRI_WORK_DIR)
      globusiri_config       sites.yaml path (default: as for the submitter)
      globusiri_validate     validate the e2e token in each transfer run (default: false;
                             GlobusIriCredManager validates and refreshes it periodically)
      globusiri_max_attempts transient failures allowed per step (default: GlobusIRI's)
      globusiri_run_id_prefix  run_id prefix (default: "harvester-")
      max_files_per_bulk     files per bulk transfer run (default: 10)
      bulk_max_wait          seconds a file waits for a full bulk before a partial one is
                             submitted (default: 300)
      dst_endpoint           storage endpoint label in e2e.endpoints (default: the site's)
      dst_path               storage Rucio base path (default: the site's e2e.stageout.dst_path)
      e2e_base_path          HPC Rucio base path the job script links the outputs to, an HPC
                             mount path; set it to read the outputs from there (keep sites.yaml's
                             e2e.base_path and the submitter's template var in sync with it)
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
        self.e2e_base_path = kwarg.get("e2e_base_path")
        self.sync_level = kwarg.get("sync_level")
        self.path_map = kwarg.get("path_map") or {}
        self.max_files_per_bulk = max(1, int(kwarg.get("max_files_per_bulk") or gu.DEFAULT_MAX_FILES_PER_BULK))
        self.bulk_max_wait = float(kwarg.get("bulk_max_wait", gu.DEFAULT_BULK_MAX_WAIT))
        self.pending_id = gu.pending_group_id("stageout", getattr(self, "queueName", None) or self.globusiri_site)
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

    def _dst_path(self):
        dst_path = self.dst_path or (self.g.site(self.globusiri_site).stageout or {}).get("dst_path")
        if not dst_path:
            raise ValueError(f"no dst_path in the queue config or sites.{self.globusiri_site}.e2e.stageout")
        return dst_path

    def _src_path(self, fileSpec):
        if self.e2e_base_path:
            # linked there by the job script
            return gu.hpc_rucio_path(self.e2e_base_path, fileSpec.scope, fileSpec.lfn)
        if not fileSpec.path:
            raise ValueError(f"output file {fileSpec.lfn} has no path")
        return self._hpc_path(fileSpec.path)

    def _manifest_line(self, fileSpec):
        if not fileSpec.scope:
            raise ValueError(f"output file {fileSpec.lfn} has no scope")
        src = self._src_path(fileSpec)
        if any(c.isspace() for c in src + fileSpec.lfn + fileSpec.scope):
            raise ValueError(f"output file {fileSpec.lfn} has whitespace in its path, scope or name: {src}")
        return f"{src} {self._dst_path()} {fileSpec.scope}:{fileSpec.lfn}"

    def _submit_bulk(self, run_id, lines):
        manifest = gu.write_manifest(self.g, run_id, lines)
        kwargs = {"manifest": manifest, "endpoint": self.dst_endpoint, "sync_level": self.sync_level, "run_id": run_id,
                  "validate": bool(self.globusiri_validate)}
        if self.globusiri_max_attempts:
            kwargs["max_attempts"] = int(self.globusiri_max_attempts)
        return self.g.e2e_submit(self.globusiri_site, "stageout", **kwargs)

    # trigger stage out: add the job's output files to the queue's pending bulk
    def trigger_stage_out(self, jobspec):
        _, errors = gu.import_globusiri()
        tmpLog = self.make_logger(_logger, f"PandaID={jobspec.PandaID}", method_name="trigger_stage_out")
        lfns = []
        try:
            for fileSpec in jobspec.get_output_file_specs(skip_done=True):
                # already pending or in a transfer that is still being checked
                if fileSpec.groupID and fileSpec.groupStatus in (gu.PENDING_GROUP_STATUS, "active"):
                    continue
                # fail early on a bad file or site configuration
                self._manifest_line(fileSpec)
                lfns.append(fileSpec.lfn)
        except (ValueError, errors.ConfigError) as e:
            tmpLog.error(str(e))
            return False, str(e)
        if not lfns:
            tmpLog.debug("no output files to stage out")
            return True, ""
        jobspec.set_groups_to_files({self.pending_id: {"lfns": lfns, "groupStatus": gu.PENDING_GROUP_STATUS}})
        tmpLog.debug(f"{len(lfns)} output files wait for a bulk transfer in {self.pending_id}")
        return True, ""

    # check stage out status
    def check_stage_out_status(self, jobspec):
        tmpLog = self.make_logger(_logger, f"PandaID={jobspec.PandaID}", method_name="check_stage_out_status")
        if any(f.groupID == self.pending_id for f in jobspec.get_output_file_specs(skip_done=True)):
            # submit the pending bulks of the queue (files of this and other jobs)
            msg = gu.submit_pending_bulks(
                self.dbInterface, self.pending_id, "stageout", self.max_files_per_bulk, self.bulk_max_wait,
                self._manifest_line, self._submit_bulk, tmpLog, self.globusiri_run_id_prefix,
            )
            # the files may now be in a bulk (also one submitted by another thread)
            self.dbInterface.refresh_file_group_info(jobspec)
            if any(f.groupID == self.pending_id for f in jobspec.get_output_file_specs(skip_done=True)):
                tmpLog.debug(f"waiting for a bulk transfer: {msg}")
                return None, f"waiting for a bulk transfer: {msg}"
        # files of a bulk that failed at submission
        failed_ids = sorted({f.groupID for f in jobspec.get_output_file_specs(skip_done=True) if f.groupID and f.groupStatus == "failed"})
        for run_id in failed_ids:
            self._set_status(jobspec, run_id, "failed")
        run_ids = sorted({f.groupID for f in jobspec.get_output_file_specs(skip_done=True) if f.groupID and f.groupStatus == "active"})
        if not run_ids:
            if failed_ids:
                return False, f"GlobusIRI stage-out bulk failed: {failed_ids}"
            return True, ""
        results = gu.check_transfer_runs(self.g, run_ids, tmpLog)
        diags = [f"GlobusIRI stage-out bulk failed: {failed_ids}"] if failed_ids else []
        failed = bool(failed_ids)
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
