import os
import shutil

from pandaharvester.harvestercore import core_utils
from pandaharvester.harvestermisc import globusiri_utils as gu
from pandaharvester.harvestersweeper.base_sweeper import BaseSweeper

baseLogger = core_utils.setup_logger("globusiri_sweeper")


class GlobusIriSweeper(BaseSweeper):
    """Kill and sweep workers submitted by GlobusIriSubmitter.

    kill_worker cancels the GlobusIRI run (its IRI job and any running Globus transfer).
    sweep_worker removes the access point and, with ``cleanup_remote: true``, the run's remote
    directories on the HPC. The local run directories under <WORK_DIR>/runs are left to
    ``globusiri clean`` (for example from cron), which also removes their index rows.

    Queue config parameters: globusiri_work_dir, globusiri_config (as for the submitter),
    cleanup_remote (default: false).
    """

    def __init__(self, **kwargs):
        BaseSweeper.__init__(self, **kwargs)
        self.globusiri_work_dir = kwargs.get("globusiri_work_dir")
        self.globusiri_config = kwargs.get("globusiri_config")
        self.cleanup_remote = kwargs.get("cleanup_remote", False)
        gu.import_globusiri()
        self.g = gu.get_globusiri(self.globusiri_work_dir, self.globusiri_config)

    def kill_worker(self, workspec):
        _, errors = gu.import_globusiri()
        tmpLog = self.make_logger(baseLogger, f"workerID={workspec.workerID}", method_name="kill_worker")
        run_id = gu.get_run_id(workspec)
        if not run_id:
            return False, "no GlobusIRI run_id to kill"
        try:
            state = self.g.cancel(run_id)
        except errors.ConfigError as e:
            # no such run (e.g. the submission failed before the run was created)
            tmpLog.warning(f"GlobusIRI run {run_id} not found, nothing to kill: {e}")
            return True, ""
        except Exception as e:
            errStr = f"Failed to cancel GlobusIRI run {run_id}: {type(e).__name__}: {e}"
            tmpLog.error(errStr)
            return False, errStr
        tmpLog.info(f"Succeeded to kill workerID={workspec.workerID} run_id={run_id} (run status {state.get('status')})")
        return True, ""

    def sweep_worker(self, workspec):
        tmpLog = self.make_logger(baseLogger, f"workerID={workspec.workerID}", method_name="sweep_worker")
        if self.cleanup_remote:
            run_id = gu.get_run_id(workspec)
            site = (workspec.workAttributes or {}).get(gu.SITE_ATTR)
            if run_id and site:
                try:
                    res = self.g.job_cleanup(site, run_id)
                    tmpLog.info(f"Removed remote directories of GlobusIRI run {run_id}: {res}")
                except Exception as e:
                    err = f"Failed to remove remote directories of GlobusIRI run {run_id}: {type(e).__name__}: {e}"
                    tmpLog.error(err)
                    return False, err
        ap = workspec.accessPoint
        if ap and os.path.exists(ap):
            try:
                shutil.rmtree(ap)
                tmpLog.info(f"Removed directory {ap}")
            except Exception as e:
                err = f"Failed to remove {ap}: {e}"
                tmpLog.error(err)
                return False, err
        else:
            tmpLog.info("Access point already removed or none provided.")
        return True, ""
