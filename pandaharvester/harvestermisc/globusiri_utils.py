"""Helpers shared by the GlobusIRI submitter, monitor and sweeper.

GlobusIRI (``pip install "globusiri[panda]"``)
submits jobs on DOE HPC facilities through the IRI API and moves files with Globus. The
plugins use its non-blocking "plugin mode": the submitter calls ``GlobusIRI.submit()`` once
per worker, the monitor calls ``GlobusIRI.monitor()`` each cycle (which also drives the
stage-in/upload/stage-out steps), and the sweeper calls ``GlobusIRI.cancel()``.

One harvester worker is one GlobusIRI run. Its run_id is stored in the worker's
workAttributes (and used as batchID).
"""

import os
import re
import shutil
import tarfile
import threading
import uuid

from pandaharvester.harvesterconfig import harvester_config

# workAttributes keys
RUN_ID_ATTR = "globusiri_run_id"
SITE_ATTR = "globusiri_site"
IRI_JOB_ID_ATTR = "globusiri_iri_job_id"
LOCAL_STDOUT_ATTR = "local_log_stdout"
LOCAL_STDERR_ATTR = "local_log_stderr"
LOCAL_RUNLOG_ATTR = "local_log_globusiri"
# push mode: {PandaID: local access point of the job}
PUSH_JOBS_ATTR = "globusiri_push_jobs"

# push mode file names, shared with the job script templates (examples/hpc/*/globusiri/*push*)
PUSH_JOBS_FILE = "globusiri_jobs.txt"  # PandaIDs, one per line; rank r runs lines r, r+N, ...
PUSH_INPUT_LINKS_FILE = "globusiri_input_links.txt"  # "LFN PATH" lines; the job links LFN -> PATH
PUSH_REPORT_DIR = "outputs"  # remote, relative to the run directory
PUSH_REPORT_SUFFIX = "_report.tar.gz"  # <PandaID>_report.tar.gz: the pilot's files for harvester
PUSH_REPORT_EXTRACTED = ".globusiri_report_extracted"

_lock = threading.Lock()
_instances = {}


def import_globusiri():
    try:
        import globusiri  # noqa: F401
        from globusiri import errors
    except ImportError as exc:
        raise ImportError('globusiri is not installed; install it with: pip install "globusiri[panda]"') from exc
    return globusiri, errors


def get_globusiri(work_dir=None, config=None):
    """A GlobusIRI instance per (work_dir, config), shared by the plugins of this process.

    work_dir: GlobusIRI WORK_DIR (default: $GLOBUSIRI_WORK_DIR, else the per-user data dir).
    config:   path to sites.yaml (default: $GLOBUSIRI_CONFIG, else <WORK_DIR>/config/sites.yaml).
    """
    globusiri, _ = import_globusiri()
    key = (work_dir, config)
    with _lock:
        g = _instances.get(key)
        if g is None:
            g = globusiri.GlobusIRI(config, work_dir=work_dir)
            _instances[key] = g
        return g


def make_run_id(workspec, prefix=None):
    """Run ID of a worker: <prefix><harvester_id>-<workerID>, limited to [A-Za-z0-9_.-]."""
    if prefix is None:
        prefix = "harvester-"
    raw = f"{prefix}{harvester_config.master.harvester_id}-{workspec.workerID}"
    return re.sub(r"[^A-Za-z0-9_.-]", "_", raw)


def get_run_id(workspec):
    """The worker's run_id, from workAttributes or else batchID."""
    attrs = workspec.workAttributes or {}
    return attrs.get(RUN_ID_ATTR) or workspec.batchID


def copy_file(src, dst, logger=None):
    """Copy src to dst (world-readable, for the web server serving logDir). Returns True on success."""
    if not src or not dst or not os.path.isfile(src):
        return False
    try:
        dst_dir = os.path.dirname(dst)
        os.makedirs(dst_dir, exist_ok=True)
        shutil.copyfile(src, dst)
        os.chmod(dst, 0o644)
        return True
    except OSError as exc:
        if logger is not None:
            logger.warning(f"failed to copy {src} to {dst}: {exc}")
        return False


def make_transfer_run_id(jobspec, direction, prefix=None):
    """Run ID of a job's E2E transfer: <prefix><harvester_id>-<PandaID>-<in|out>-<random>.

    The random suffix keeps it unique when harvester retries the stage-in/out of the same job."""
    if prefix is None:
        prefix = "harvester-"
    tag = "in" if direction == "stagein" else "out"
    raw = f"{prefix}{harvester_config.master.harvester_id}-{jobspec.PandaID}-{tag}-{uuid.uuid4().hex[:8]}"
    return re.sub(r"[^A-Za-z0-9_.-]", "_", raw)


def check_transfer_runs(g, run_ids, logger):
    """One monitor pass over E2E transfer runs.

    Returns {run_id: (code, diag)} with code True (succeeded), False (failed or cancelled)
    or None (still running, busy, or a transient error)."""
    _, errors = import_globusiri()
    out = {}
    try:
        results = g.monitor(list(run_ids)) if run_ids else {}
    except Exception as exc:
        logger.error(f"GlobusIRI monitor failed: {type(exc).__name__}: {exc}")
        return {rid: (None, f"GlobusIRI monitor failed: {exc}") for rid in run_ids}
    for rid in run_ids:
        r = results.get(rid)
        if not isinstance(r, dict):
            try:
                g.run_state(rid)
            except errors.ConfigError as exc:
                out[rid] = (False, f"GlobusIRI transfer run {rid} not found: {exc}")
                continue
            except Exception:
                pass
            out[rid] = (None, f"GlobusIRI transfer run {rid}: {r}")
            continue
        plugin_status = r.get("plugin_status")
        if plugin_status == "finished":
            out[rid] = (True, "")
        elif plugin_status in ("failed", "cancelled"):
            out[rid] = (False, f"GlobusIRI transfer run {rid} {r.get('status')}: {r.get('message') or r.get('last_error') or ''}")
        else:
            out[rid] = (None, f"GlobusIRI transfer run {rid} {r.get('status')} at step {r.get('current_step')}")
    return out


def extract_report(tar_path, dest_dir, logger=None):
    """Extract a push-mode report tarball (worker_attributes.json, jobReport.json,
    event_status.dump.json, ...) into dest_dir. Only plain files at the top level are taken.
    Returns the list of extracted names."""
    names = []
    os.makedirs(dest_dir, exist_ok=True)
    with tarfile.open(tar_path, "r:*") as tar:
        for member in tar.getmembers():
            name = member.name[2:] if member.name.startswith("./") else member.name
            if not member.isfile() or not name or "/" in name or name.startswith("."):
                if logger is not None and name not in ("", "."):
                    logger.warning(f"{tar_path}: skipping member {member.name}")
                continue
            src = tar.extractfile(member)
            dst = os.path.join(dest_dir, name)
            tmp = dst + ".globusiri.tmp"
            with open(tmp, "wb") as out:
                shutil.copyfileobj(src, out)
            os.replace(tmp, dst)
            names.append(name)
    return names


def write_manifest(g, run_id, lines):
    """Write a bulk transfer manifest ("SRC DST [SCOPE[:NAME]]" lines) for a transfer run to
    <WORK_DIR>/manifests/<run_id>.txt and return its path. It stays there as the record of
    what the run moved (and can be given to `globusiri e2e cleanup --manifest`)."""
    manifest_dir = os.path.join(str(g.config.paths.root), "manifests")
    os.makedirs(manifest_dir, exist_ok=True)
    path = os.path.join(manifest_dir, f"{run_id}.txt")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(f"# harvester GlobusIRI transfer run {run_id}\n")
        f.writelines(f"{line}\n" for line in lines)
    os.replace(tmp, path)
    return path
