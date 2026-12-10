"""Helpers shared by the GlobusIRI submitter, monitor and sweeper.

GlobusIRI (``pip install "globusiri[panda]"``)
submits jobs on DOE HPC facilities through the IRI API and moves files with Globus. The
plugins use its non-blocking "plugin mode": the submitter calls ``GlobusIRI.submit()`` once
per worker, the monitor calls ``GlobusIRI.monitor()`` each cycle (which also drives the
stage-in/upload/stage-out steps), and the sweeper calls ``GlobusIRI.cancel()``.

One harvester worker is one GlobusIRI run. Its run_id is stored in the worker's
workAttributes (and used as batchID).

GlobusIRI uses harvester's resources: sites.yaml from harvester's config directory, the
harvester database for its run index, and harvester's PanDA connection ([pandacon] URL and
x509/OIDC credentials) for PanDA user secrets (upload_to_panda / download_from_panda).
"""

import os
import posixpath
import re
import shutil
import tarfile
import threading
import uuid

from pandaharvester.harvesterconfig import harvester_config
from pandaharvester.harvestercore import core_utils

_logger = core_utils.setup_logger("globusiri_utils")

# sites.yaml of the harvester integration, in harvester's config directory
SITES_CONFIG_NAME = "globusiri_sites.yaml"

# workAttributes keys
RUN_ID_ATTR = "globusiri_run_id"
SITE_ATTR = "globusiri_site"
IRI_JOB_ID_ATTR = "globusiri_iri_job_id"
LOCAL_STDOUT_ATTR = "local_log_stdout"
LOCAL_STDERR_ATTR = "local_log_stderr"
LOCAL_RUNLOG_ATTR = "local_log_globusiri"
# where GlobusIRI downloads the run's stdout/stderr and other files (the worker's log dir)
LOCAL_DOWNLOAD_DIR_ATTR = "globusiri_download_dir"
# push mode: {PandaID: local access point of the job}
PUSH_JOBS_ATTR = "globusiri_push_jobs"

# push mode file names, shared with the job script templates (examples/hpc/*/globusiri/*push*)
PUSH_JOBS_FILE = "globusiri_jobs.txt"  # PandaIDs, one per line; rank r runs lines r, r+N, ...
PUSH_INPUT_LINKS_FILE = "globusiri_input_links.txt"  # "LFN PATH" lines; the job links LFN -> PATH
PUSH_REPORT_DIR = "outputs"  # remote, relative to the run directory
PUSH_REPORT_SUFFIX = "_report.tar.gz"  # <PandaID>_report.tar.gz: the pilot's files for harvester
PUSH_REPORT_EXTRACTED = ".globusiri_report_extracted"
PUSH_OUTPUT_ARCHIVE = "globusiri_outputs.tar.gz"  # the job packs the outputs directory into it (archive_outputs)

_lock = threading.Lock()
_instances = {}
_initialized_work_dirs = set()


def import_globusiri():
    try:
        import globusiri  # noqa: F401
        from globusiri import errors
    except ImportError as exc:
        raise ImportError("globusiri is not installed; install it with: pip install globusiri") from exc
    return globusiri, errors


def harvester_config_dir():
    """Harvester's configuration directory: $PANDA_HOME/etc/panda, else /etc/panda."""
    if "PANDA_HOME" in os.environ:
        return os.path.join(os.environ["PANDA_HOME"], "etc/panda")
    return "/etc/panda"


def default_config_path(config=None):
    """sites.yaml of the harvester integration: config if given, else $GLOBUSIRI_CONFIG, else
    <harvester config dir>/globusiri_sites.yaml if it exists, else None (GlobusIRI's own
    default, <WORK_DIR>/config/sites.yaml)."""
    if config:
        return config
    if os.environ.get("GLOBUSIRI_CONFIG"):
        return os.environ["GLOBUSIRI_CONFIG"]
    path = os.path.join(harvester_config_dir(), SITES_CONFIG_NAME)
    return path if os.path.isfile(path) else None


def harvester_db_url():
    """SQLAlchemy URL of the harvester MariaDB/MySQL database, or None if harvester uses SQLite."""
    db = getattr(harvester_config, "db", None)
    if db is None or getattr(db, "engine", None) != "mariadb":
        return None
    from sqlalchemy.engine import URL

    driver = "mysql+mysqldb" if getattr(db, "useMySQLdb", False) is True else "mysql+mysqlconnector"
    url = URL.create(
        driver,
        username=db.user,
        password=db.password,
        host=getattr(db, "host", "127.0.0.1"),
        port=int(getattr(db, "port", 3306)),
        database=db.schema,
    )
    # str(url) would mask the password
    return url.render_as_string(hide_password=False)


def init_work_dir(work_dir, config_path):
    """Initialize GlobusIRI's WORK_DIR (once per process and WORK_DIR), like ``globusiri init``:
    create config/, tokens/ (0700), runs/, logs/, jobs/, ... and the example job files, keeping
    existing files. If no sites.yaml is configured (config_path is None) and
    <WORK_DIR>/config/sites.yaml does not exist, it is created from harvester's template
    (<harvester config dir>/globusiri_sites.yaml.rpmnew) if installed, else from GlobusIRI's
    example; review it, or put the real one at <harvester config dir>/globusiri_sites.yaml.
    An explicitly configured sites.yaml (globusiri_config or $GLOBUSIRI_CONFIG) is never created."""
    _, errors = import_globusiri()
    from globusiri.api import init as globusiri_init
    from globusiri.paths import Paths

    paths = Paths(work_dir) if work_dir else Paths()
    if str(paths.root) in _initialized_work_dirs:
        return
    try:
        paths.root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OSError(
            f"cannot create GlobusIRI WORK_DIR {paths.root} ({exc}); set a writable one with globusiri_work_dir "
            "in the queue config (or credmanager pluginConfigs), or $GLOBUSIRI_WORK_DIR"
        ) from exc
    seeded = None
    if config_path is None and not paths.default_config.exists():
        template = os.path.join(harvester_config_dir(), SITES_CONFIG_NAME + ".rpmnew")
        if os.path.isfile(template):
            paths.config_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(template, paths.default_config)
            seeded = template
    try:
        res = globusiri_init(str(paths.root))
        if config_path is None and seeded is None and paths.default_config in res.get("written", []):
            seeded = "GlobusIRI's example sites.yaml"
    except errors.ConfigError as exc:
        # e.g. WORK_DIR inside a git work tree: still create the directories
        _logger.warning(f"globusiri init of WORK_DIR {paths.root} failed: {exc}; only creating its directories")
        paths.ensure()
    if seeded:
        _logger.warning(
            f"no GlobusIRI sites.yaml was configured; created {paths.default_config} from {seeded}. Review it, "
            f"or put the real one at {os.path.join(harvester_config_dir(), SITES_CONFIG_NAME)} (or set globusiri_config)"
        )
    _logger.debug(f"GlobusIRI WORK_DIR {paths.root} initialized")
    _initialized_work_dirs.add(str(paths.root))


def _load_config(work_dir, config_path):
    """Load sites.yaml; put the run index in the harvester database unless $GLOBUSIRI_DATABASE_URL
    or database.url in sites.yaml chooses one."""
    from globusiri.config import load_config
    from globusiri.orm import ENV_URL, DatabaseConfig
    from globusiri.paths import Paths

    paths = Paths(work_dir) if work_dir else Paths()
    cfg = load_config(config_path, paths=paths)
    db_raw = cfg.raw.get("database") or {}
    if not os.environ.get(ENV_URL) and not db_raw.get("url"):
        url = harvester_db_url()
        if url:
            cfg.database = DatabaseConfig({**db_raw, "url": url}, paths.runs_dir)
    _logger.debug(f"GlobusIRI config {cfg.path}, WORK_DIR {paths.root}, run index {cfg.database}")
    return cfg


class HarvesterPandaClient:
    """PanDA user secrets through harvester's PanDA connection ([pandacon]: server URL, x509 cert/key
    or OIDC token and origin, multihost_auth_config), with pandaclient.Client's interface, for
    globusiri.panda_secrets.set_client. pandaclient would instead read PANDA_URL_SSL,
    X509_USER_PROXY, PANDA_AUTH*, ... from the environment."""

    def __init__(self):
        self._communicator = None
        self._comm_lock = threading.Lock()

    def _comm(self):
        with self._comm_lock:
            if self._communicator is None:
                from pandaharvester.harvestercore.communicator_pool import CommunicatorPool

                self._communicator = CommunicatorPool()
            return self._communicator

    def set_user_secret(self, key, value):
        ok, msg = self._comm().set_user_secret(key, value)
        return 0, (bool(ok), msg)

    def get_user_secrets(self):
        secrets, msg = self._comm().get_user_secrets()
        if secrets is None:
            return 0, (False, msg)
        return 0, (True, secrets)


_panda_client = None


def use_harvester_panda():
    """Make GlobusIRI talk to PanDA through harvester's connection (once per process)."""
    global _panda_client
    if _panda_client is not None or getattr(harvester_config, "pandacon", None) is None:
        return
    try:
        from globusiri import panda_secrets
    except ImportError:
        return
    if not hasattr(panda_secrets, "set_client"):
        _logger.warning("this globusiri version has no panda_secrets.set_client; PanDA secrets use panda-client and its environment")
        _panda_client = False
        return
    _panda_client = HarvesterPandaClient()
    panda_secrets.set_client(_panda_client)
    _logger.debug("GlobusIRI uses harvester's PanDA connection for PanDA user secrets")


def get_globusiri(work_dir=None, config=None):
    """A GlobusIRI instance per (work_dir, config), shared by the plugins of this process.

    work_dir: GlobusIRI WORK_DIR (default: $GLOBUSIRI_WORK_DIR, else the per-user data dir).
    config:   path to sites.yaml (default: see default_config_path).
    WORK_DIR is initialized (directories, example files, sites.yaml if none) on first use.
    The run index is the harvester database when harvester uses MariaDB (see _load_config), and
    PanDA user secrets go through harvester's PanDA connection (see use_harvester_panda).
    """
    globusiri, _ = import_globusiri()
    use_harvester_panda()
    config_path = default_config_path(config)
    key = (work_dir, config_path)
    with _lock:
        g = _instances.get(key)
        if g is None:
            init_work_dir(work_dir, config_path)
            g = globusiri.GlobusIRI(_load_config(work_dir, config_path), work_dir=work_dir)
            _instances[key] = g
        return g


def make_readable(path):
    """chmod 644 path if it exists (GlobusIRI creates run logs 0600; the web server serving logDir
    must read them)."""
    try:
        if path and os.path.isfile(path):
            os.chmod(path, 0o644)
    except OSError:
        pass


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


def copy_run_files(run_dir, worker_dir, run_id, logger=None, job=False):
    """Copy the GlobusIRI run's state.json (and, with job=True, its resolved job.yaml) into the
    worker's directory as <run_id>.state.json and <run_id>.job.yaml. They hold paths and IDs,
    no token values."""
    if not run_dir or not worker_dir:
        return
    names = (("job.yaml", "job.yaml"), ("state.json", "state.json")) if job else (("state.json", "state.json"),)
    for src_name, suffix in names:
        copy_file(os.path.join(str(run_dir), src_name), os.path.join(worker_dir, f"{run_id}.{suffix}"), logger)


def make_transfer_run_id(jobspec, direction, prefix=None):
    """Run ID of a job's E2E transfer: <prefix><harvester_id>-<PandaID>-<in|out>-<random>.

    The random suffix keeps it unique when harvester retries the stage-in/out of the same job."""
    if prefix is None:
        prefix = "harvester-"
    tag = "in" if direction == "stagein" else "out"
    raw = f"{prefix}{harvester_config.master.harvester_id}-{jobspec.PandaID}-{tag}-{uuid.uuid4().hex[:8]}"
    return re.sub(r"[^A-Za-z0-9_.-]", "_", raw)


def e2e_base_path(g, site, base_path=None, logger=None):
    """The HPC Rucio base path (an HPC mount path) of a site's E2E transfers.

    base_path: the queue config's ``e2e_base_path``, which wins over the site's
    ``sites.<site>.e2e.base_path`` in sites.yaml. Keep sites.yaml in sync with it: GlobusIRI's
    own commands (e2e stagein/stageout --rucio, e2e cleanup) still use sites.yaml.
    """
    site_base_path = g.site(site).e2e_base_path
    if base_path:
        if site_base_path and site_base_path.rstrip("/") != base_path.rstrip("/") and logger is not None:
            logger.debug(f"e2e_base_path {base_path} from the queue config, not sites.{site}.e2e.base_path {site_base_path}")
        return base_path
    if not site_base_path:
        raise ValueError(f"no e2e_base_path in the queue config or sites.{site}.e2e.base_path")
    return site_base_path


def hpc_rucio_path(base_path, scope, lfn):
    """Rucio deterministic path of SCOPE:LFN under base_path (as GlobusIRI and the job scripts)."""
    from globusiri.staging.e2e import rucio_path

    return rucio_path(base_path, scope, lfn)


# bulk transfers: files of several jobs wait in a pending group until a bulk is full or old enough
DEFAULT_MAX_FILES_PER_BULK = 10
DEFAULT_BULK_MAX_WAIT = 300  # seconds
PENDING_GROUP_STATUS = "pending"
BULK_LOCK_INTERVAL = 120  # seconds


def pending_group_id(direction, queue_name):
    """groupID of the files waiting for a bulk transfer of a queue: globusiri-pending-<in|out>-<queue>."""
    tag = "in" if direction == "stagein" else "out"
    return re.sub(r"[^A-Za-z0-9_.-]", "_", f"globusiri-pending-{tag}-{queue_name}")


def make_bulk_run_id(direction, prefix=None):
    """Run ID of a bulk E2E transfer: <prefix><harvester_id>-bulk-<in|out>-<random>."""
    if prefix is None:
        prefix = "harvester-"
    tag = "in" if direction == "stagein" else "out"
    raw = f"{prefix}{harvester_config.master.harvester_id}-bulk-{tag}-{uuid.uuid4().hex[:8]}"
    return re.sub(r"[^A-Za-z0-9_.-]", "_", raw)


def submit_pending_bulks(db, pending_id, direction, max_files, max_wait, make_line, submit, logger, prefix=None):
    """Submit the files waiting in the pending group pending_id (files of any job of the queue)
    as bulk transfer runs of at most max_files files each. Full bulks are submitted at once; the
    remaining files are submitted when the oldest of them has waited max_wait seconds.

    make_line(fileSpec) returns the file's manifest line; submit(run_id, lines) submits the run and
    returns its state dict. The files of a submitted bulk get groupID=<run_id> and groupStatus
    active (or failed). A file needed by several jobs is transferred once (harvester sets groups
    by LFN). Returns a message for the caller's log."""
    _, errors = import_globusiri()
    if not db.get_object_lock(pending_id, lock_interval=BULK_LOCK_INTERVAL):
        return "another thread is submitting the pending bulk"
    try:
        file_specs = db.get_files_with_group_id(pending_id)
        if not file_specs:
            return "no files pending"
        by_lfn = {}
        for f in file_specs:
            by_lfn.setdefault(f.lfn, f)
        specs = sorted(by_lfn.values(), key=lambda f: (f.groupUpdateTime or core_utils.naive_utcnow(), f.lfn))
        times = [f.groupUpdateTime for f in specs if f.groupUpdateTime]
        oldest = min(times) if times else None
        waited = (core_utils.naive_utcnow() - oldest).total_seconds() if oldest else 0
        chunks = [specs[i : i + max_files] for i in range(0, len(specs), max_files)]
        if waited < max_wait:
            chunks = [c for c in chunks if len(c) >= max_files]
        if not chunks:
            return f"{len(specs)} files pending (< {max_files} per bulk), oldest waited {int(waited)}s < {int(max_wait)}s"
        msgs = []
        for chunk in chunks:
            run_id = make_bulk_run_id(direction, prefix)
            pandaids = sorted({str(f.PandaID) for f in chunk})
            try:
                lines = [make_line(f) for f in chunk]
            except (ValueError, KeyError) as exc:
                logger.error(f"bulk {run_id}: {exc}; failing its {len(chunk)} files (PandaIDs {pandaids})")
                db.set_file_group(chunk, run_id, "failed")
                msgs.append(f"bulk {run_id} failed: {exc}")
                continue
            try:
                state = submit(run_id, lines)
            except errors.ConfigError as exc:
                logger.error(f"bulk {run_id}: configuration error: {exc}; failing its {len(chunk)} files (PandaIDs {pandaids})")
                db.set_file_group(chunk, run_id, "failed")
                msgs.append(f"bulk {run_id} failed: {exc}")
                continue
            except Exception as exc:
                # e.g. the index database is unreachable: the files stay pending, retried later
                logger.error(f"bulk {run_id} submission failed: {type(exc).__name__}: {exc}; files stay pending")
                msgs.append(f"bulk submission failed: {exc}")
                break
            failed = state.get("plugin_status") in ("failed", "cancelled")
            db.set_file_group(chunk, run_id, "failed" if failed else "active")
            if failed:
                msg = f"bulk {run_id} {state.get('status')}: {state.get('message') or state.get('last_error')}"
                logger.error(msg)
            else:
                e2e = (state.get("steps") or {}).get(f"e2e_{direction}") or {}
                msg = f"submitted bulk {run_id} with {len(chunk)} files of PandaIDs {pandaids}: status={state.get('status')} task_ids={e2e.get('task_ids')}"
                logger.debug(msg)
            msgs.append(msg)
        return "; ".join(msgs)
    finally:
        db.release_object_lock(pending_id)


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


def list_tar_members(tar_path):
    """Members of a tarball as "name(type,size)" strings, for logs."""
    out = []
    with tarfile.open(tar_path, "r:*") as tar:
        for m in tar.getmembers():
            kind = "file" if m.isfile() else "dir" if m.isdir() else "link" if (m.issym() or m.islnk()) else "other"
            out.append(f"{m.name}({kind},{m.size}B)")
    return out


def extract_push_report_archives(archive_path, dest_dir, logger=None):
    """Extract the per-job report archives (<...>/<PandaID>_report.tar.gz, regular files only)
    from the run's output archive (globusiri_outputs.tar.gz, which holds the outputs directory)
    into dest_dir/<PandaID>_report.tar.gz; ones already in dest_dir are kept. Returns
    {basename: "extracted" or "exists"}."""
    result = {}
    os.makedirs(dest_dir, exist_ok=True)
    with tarfile.open(archive_path, "r:*") as tar:
        for member in tar.getmembers():
            base = posixpath.basename(member.name.rstrip("/"))
            if not member.isfile() or not base.endswith(PUSH_REPORT_SUFFIX) or base.startswith("."):
                continue
            dst = os.path.join(dest_dir, base)
            if os.path.isfile(dst):
                result[base] = "exists"
                continue
            tmp = dst + ".globusiri.tmp"
            with tar.extractfile(member) as src, open(tmp, "wb") as out:
                shutil.copyfileobj(src, out)
            os.replace(tmp, dst)
            result[base] = "extracted"
    if logger is not None:
        logger.debug(f"{archive_path}: report archives into {dest_dir}: {result}")
    return result


def link_files(src_dir, names, dest_dir, logger=None):
    """Symlink src_dir/<name> as dest_dir/<name> for each name (replacing what is there).
    Returns the names linked."""
    os.makedirs(dest_dir, exist_ok=True)
    linked = []
    for name in names:
        src = os.path.join(src_dir, name)
        dst = os.path.join(dest_dir, name)
        tmp = dst + ".globusiri.lnk"
        try:
            if os.path.lexists(tmp):
                os.remove(tmp)
            os.symlink(src, tmp)
            os.replace(tmp, dst)
            linked.append(name)
        except OSError as e:
            if logger is not None:
                logger.error(f"failed to link {src} as {dst}: {e}")
    return linked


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
