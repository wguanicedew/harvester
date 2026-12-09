import json
import os
import time

from pandaharvester.harvestercore import core_utils
from pandaharvester.harvestercore.plugin_base import PluginBase
from pandaharvester.harvestermisc import globusiri_utils as gu

# logger
_logger = core_utils.setup_logger("globusiri_preparator")


# preparator using GlobusIRI E2E transfers (Globus Transfer: storage endpoint -> HPC)
class GlobusIriPreparator(PluginBase):
    """Stage input files in to the HPC with tracked GlobusIRI E2E transfers, in bulks.

    Bulk transfers: trigger_preparation puts a job's input files into the queue's pending group
    (groupID globusiri-pending-in-<queue>). check_stage_in_status submits the pending files of all
    jobs of the queue as bulks of at most ``max_files_per_bulk`` files (default 10); a bulk may hold
    files of several jobs. Full bulks are submitted at once, the rest when the oldest pending file
    has waited ``bulk_max_wait`` seconds (default 300). Each bulk is one tracked transfer run
    (``GlobusIRI.e2e_submit(site, "stagein", manifest=...)``) with a manifest
    (<WORK_DIR>/manifests/<run_id>.txt, "SRC DST" lines; GlobusIRI splits it into Globus tasks of
    e2e.max_files_per_task); its run_id (<prefix><harvester_id>-bulk-in-<random>) becomes the
    files' groupID. A file needed by several jobs is transferred once. If a bulk fails, the jobs
    of all its files fail their stage-in.

    Files staged in once are not transferred again: when a stage-in run finishes, each of its
    files is recorded in <WORK_DIR>/staged/<site>/<scope>/<lfn>.json. A later job (e.g. the retry
    of a failed job) that needs a recorded file uses it as it is, without a transfer, unless the
    record is older than ``staged_max_age``.

    Each file is read from its Rucio deterministic path under ``src_path`` (default: the site's
    ``e2e.stagein.src_path``) on ``e2e.stagein.src_endpoint`` and written to its Rucio
    deterministic path under ``e2e_base_path`` (an HPC mount path; default: the site's
    ``e2e.base_path``), which is also the path the job gets (resolve_input_paths). Files that already exist on the HPC are skipped by
    Globus (e2e.sync_level).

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
      staged_max_age         seconds a record of a staged-in file is trusted; 0: always
                             (default: 0). Delete the records of files removed from the HPC
      src_endpoint           storage endpoint label in e2e.endpoints (default: the site's)
      src_path               storage Rucio base path (default: the site's e2e.stagein.src_path)
      e2e_base_path          HPC Rucio base path the inputs go to, an HPC mount path (default:
                             the site's e2e.base_path; keep sites.yaml in sync with it)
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
        self.e2e_base_path = kwarg.get("e2e_base_path")
        self.sync_level = kwarg.get("sync_level")
        self.max_files_per_bulk = max(1, int(kwarg.get("max_files_per_bulk") or gu.DEFAULT_MAX_FILES_PER_BULK))
        self.bulk_max_wait = float(kwarg.get("bulk_max_wait", gu.DEFAULT_BULK_MAX_WAIT))
        self.staged_max_age = float(kwarg.get("staged_max_age") or 0)
        self.pending_id = gu.pending_group_id("stagein", getattr(self, "queueName", None) or self.globusiri_site)
        gu.import_globusiri()
        self.g = gu.get_globusiri(self.globusiri_work_dir, self.globusiri_config)

    def _hpc_path(self, scope, lfn):
        base_path = gu.e2e_base_path(self.g, self.globusiri_site, self.e2e_base_path)
        return gu.hpc_rucio_path(base_path, scope, lfn)

    def _src_path(self, scope, lfn):
        from globusiri.staging.e2e import rucio_path

        src_path = self.src_path or (self.g.site(self.globusiri_site).stagein or {}).get("src_path")
        if not src_path:
            raise ValueError(f"no src_path in the queue config or sites.{self.globusiri_site}.e2e.stagein")
        return rucio_path(src_path, scope, lfn)

    def _manifest_line(self, fileSpec):
        if not fileSpec.scope:
            raise ValueError(f"input file {fileSpec.lfn} has no scope")
        return f"{self._src_path(fileSpec.scope, fileSpec.lfn)} {self._hpc_path(fileSpec.scope, fileSpec.lfn)}"

    def _submit_bulk(self, run_id, lines):
        manifest = gu.write_manifest(self.g, run_id, lines)
        kwargs = {"manifest": manifest, "endpoint": self.src_endpoint, "sync_level": self.sync_level, "run_id": run_id,
                  "validate": bool(self.globusiri_validate)}
        if self.globusiri_max_attempts:
            kwargs["max_attempts"] = int(self.globusiri_max_attempts)
        return self.g.e2e_submit(self.globusiri_site, "stagein", **kwargs)

    def _staged_record(self, scope, lfn):
        """Path of the record of a file staged in to the site: <WORK_DIR>/staged/<site>/<scope>/<lfn>.json."""
        safe = lambda x: x.replace("/", "_")
        return os.path.join(str(self.g.config.paths.root), "staged", safe(self.globusiri_site), safe(scope), f"{safe(lfn)}.json")

    def _is_staged(self, scope, lfn):
        """True if the file was staged in by an earlier transfer run (and the record is not too old)."""
        path = self._staged_record(scope, lfn)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return False
        return not self.staged_max_age or time.time() - mtime < self.staged_max_age

    def _record_staged(self, jobspec, run_id, logger):
        """Record the job's files moved by the finished stage-in run run_id."""
        for fileSpec in jobspec.inFiles:
            if fileSpec.groupID != run_id or not fileSpec.scope:
                continue
            path = self._staged_record(fileSpec.scope, fileSpec.lfn)
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                tmp = f"{path}.{os.getpid()}.tmp"
                with open(tmp, "w") as f:
                    json.dump({"scope": fileSpec.scope, "lfn": fileSpec.lfn, "path": self._hpc_path(fileSpec.scope, fileSpec.lfn),
                               "run_id": run_id, "PandaID": jobspec.PandaID, "time": time.time()}, f)
                os.replace(tmp, path)
            except (OSError, ValueError) as e:
                logger.warning(f"failed to record staged-in file {fileSpec.scope}:{fileSpec.lfn}: {e}")

    # trigger preparation: add the job's input files to the queue's pending bulk
    def trigger_preparation(self, jobspec):
        _, errors = gu.import_globusiri()
        tmpLog = self.make_logger(_logger, f"PandaID={jobspec.PandaID}", method_name="trigger_preparation")
        inFiles = jobspec.get_input_file_attributes(skip_ready=True)
        groups = {f.lfn: f.groupStatus for f in jobspec.inFiles if f.groupID}
        lfns, reused = [], []
        try:
            for lfn, attrs in inFiles.items():
                # already pending or in a transfer that is still being checked
                if groups.get(lfn) in (gu.PENDING_GROUP_STATUS, "active"):
                    continue
                scope = attrs.get("scope")
                if not scope:
                    raise ValueError(f"input file {lfn} has no scope")
                # fail early on a bad site configuration
                self._src_path(scope, lfn)
                self._hpc_path(scope, lfn)
                # staged in by an earlier job (e.g. the job this one retries): no transfer
                if self._is_staged(scope, lfn):
                    reused.append(lfn)
                    continue
                lfns.append(lfn)
        except (ValueError, errors.ConfigError) as e:
            tmpLog.error(str(e))
            return False, str(e)
        if reused:
            tmpLog.debug(f"{len(reused)} input files already staged in, not transferred again: {reused}")
        if not lfns:
            tmpLog.debug("no input files to stage in")
            return True, ""
        jobspec.set_groups_to_files({self.pending_id: {"lfns": lfns, "groupStatus": gu.PENDING_GROUP_STATUS}})
        tmpLog.debug(f"{len(lfns)} input files wait for a bulk transfer in {self.pending_id}")
        return True, ""

    # check status
    def check_stage_in_status(self, jobspec):
        tmpLog = self.make_logger(_logger, f"PandaID={jobspec.PandaID}", method_name="check_stage_in_status")
        groups = jobspec.get_groups_of_input_files(skip_ready=True)
        if self.pending_id in groups:
            # submit the pending bulks of the queue (files of this and other jobs)
            msg = gu.submit_pending_bulks(
                self.dbInterface, self.pending_id, "stagein", self.max_files_per_bulk, self.bulk_max_wait,
                self._manifest_line, self._submit_bulk, tmpLog, self.globusiri_run_id_prefix,
            )
            # the files may now be in a bulk (also one submitted by another thread)
            self.dbInterface.refresh_file_group_info(jobspec)
            groups = jobspec.get_groups_of_input_files(skip_ready=True)
            if self.pending_id in groups:
                tmpLog.debug(f"waiting for a bulk transfer: {msg}")
                return None, f"waiting for a bulk transfer: {msg}"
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
                self._record_staged(jobspec, run_id, tmpLog)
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
        if any(info.get("groupStatus") == "failed" for info in groups.values()):
            return False, "GlobusIRI stage-in failed"
        return True, ""

    # resolve input file paths
    def resolve_input_paths(self, jobspec):
        inFiles = jobspec.get_input_file_attributes()
        for lfn, attrs in inFiles.items():
            attrs["path"] = self._hpc_path(attrs["scope"], lfn)
        jobspec.set_input_file_paths(inFiles)
        return True, ""
