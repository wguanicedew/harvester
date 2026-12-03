"""globusiri-harvester: set up GlobusIRI for the harvester GlobusIRI plugins.

    globusiri-harvester init [--queue-config FILE] [--work-dir DIR] [--job NAME ...]
                             [--source DIR ...] [--force] [--dry-run]

init reads harvester's queue config and, for every GlobusIRI WORK_DIR in it
(globusiri_work_dir of the queues' plugins):

  * initializes the WORK_DIR as the plugins do at start (config/, tokens/, runs/, logs/, jobs/,
    templates/, ...; sites.yaml from harvester's template if none is configured), and
  * installs the job files the queues use (globusiri_job) into <WORK_DIR>/jobs/, the
    template_file/script_file each job file names into <WORK_DIR>/templates/, and the inputs it
    names by a path (such as inputs.pilotWrapper:
    /data/harvester/globusiri_work/templates/alcf_wrapper-wrapper-3.sh; relative: under
    <WORK_DIR>) at that path, from harvester's GlobusIRI examples
    (examples/hpc/{nersc,alcf}/globusiri) or --source directories.

Existing files are kept unless --force; absolute paths in the queue config are only checked.
Run it as the user harvester runs as: GlobusIRI creates tokens/ with mode 0700.
"""

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

# examples bundled in the wheel (pyproject.toml force-include) and in a source checkout
_PKG_EXAMPLES = Path(__file__).resolve().parent.parent / "harvestermisc" / "globusiri_examples"
_SRC_EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "hpc"
# keys of a job file that name a file in <WORK_DIR>/templates/
_TEMPLATE_KEYS = ("template_file", "script_file")


def _read_env_file(path):
    """KEY=VALUE lines of a systemd-style environment file (harvester's etc/sysconfig/panda_harvester_env)."""
    env = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip().removeprefix("export ").strip()
                env[key] = os.path.expandvars(val.strip().strip("\"'"))
    except OSError:
        pass
    return env


def _setup_harvester_env():
    """Set up the environment harvester's services and harvester-admin get from
    etc/sysconfig/panda_harvester_env: PANDA_HOME (harvester's config is in $PANDA_HOME/etc/panda)
    and site-packages/pandacommon on the module path (harvester imports liveconfigparser,
    pandalogger, ... from there). A console script installed by pip does not get it."""
    import importlib.util

    env_file = _read_env_file(os.path.join(sys.prefix, "etc", "sysconfig", "panda_harvester_env"))
    if not os.environ.get("PANDA_HOME"):
        home = env_file.get("PANDA_HOME")
        if not home and os.path.isfile(os.path.join(sys.prefix, "etc", "panda", "panda_harvester.cfg")):
            home = sys.prefix
        if home:
            os.environ["PANDA_HOME"] = home
    paths = [p for p in env_file.get("PYTHONPATH", "").split(":") if p]
    try:
        spec = importlib.util.find_spec("pandacommon")
    except (ImportError, ValueError):
        spec = None
    if spec and spec.submodule_search_locations:
        paths += list(spec.submodule_search_locations)
    for p in reversed(paths):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)


def _default_queue_config():
    """harvester's queue config file ([qconf] configFile), resolved as harvester does; None if unknown."""
    try:
        from pandaharvester.harvesterconfig import harvester_config

        name = harvester_config.qconf.configFile
    except Exception:
        name = "panda_queueconfig.json"
    if os.path.isabs(name):
        return name
    from pandaharvester.harvestermisc.globusiri_utils import harvester_config_dir

    return os.path.join(harvester_config_dir(), name)


def _queue_settings(queue_config):
    """{work_dir: {"config": sites.yaml or None, "jobs": {job: [queues]}}} from the queue config."""
    with open(queue_config) as f:
        qconf = json.load(f)
    out = {}
    for queue, entry in qconf.items():
        if not isinstance(entry, dict):
            continue
        sections = [s for s in entry.values() if isinstance(s, dict)]
        work_dirs = {s["globusiri_work_dir"] for s in sections if s.get("globusiri_work_dir")}
        configs = {s["globusiri_config"] for s in sections if s.get("globusiri_config")}
        jobs = {s["globusiri_job"] for s in sections if s.get("globusiri_job")}
        if not (work_dirs or jobs):
            continue
        # plugins without globusiri_work_dir use $GLOBUSIRI_WORK_DIR or GlobusIRI's default (None)
        for wd in work_dirs or {None}:
            d = out.setdefault(wd, {"config": None, "jobs": {}})
            if configs:
                d["config"] = sorted(configs)[0]
            for job in jobs:
                d["jobs"].setdefault(job, []).append(queue)
    return out


def _source_dirs(extra):
    dirs = [Path(d).expanduser() for d in extra or []]
    dirs += [d for d in (_PKG_EXAMPLES, _SRC_EXAMPLES) if d.is_dir()]
    return dirs


def _find_source(name, sources):
    """The file `name` (a base name or relative path) in the source directories, searched recursively."""
    for d in sources:
        direct = d / name
        if direct.is_file():
            return direct
        for p in sorted(d.rglob(Path(name).name)):
            if p.is_file():
                return p
    return None


def _job_refs(job_file):
    """Files a job file needs in the WORK_DIR: [(name, kind)] with kind "template" for
    template_file/script_file (in <WORK_DIR>/templates/) and "input" for inputs given as a
    path relative to WORK_DIR or absolute (e.g. inputs.pilotWrapper:
    /data/harvester/globusiri_work/templates/alcf_wrapper-wrapper-3.sh). Inputs with $variables
    or ~ are left out."""
    import yaml

    with open(job_file) as f:
        data = yaml.safe_load(f) or {}
    refs = [(data[k], "template") for k in _TEMPLATE_KEYS if isinstance(data.get(k), str) and data.get(k)]
    inputs = data.get("inputs") or {}
    if isinstance(inputs, dict):
        for value in inputs.values():
            if isinstance(value, str) and value and not value.startswith(("~", "$")) and ".." not in Path(value).parts:
                refs.append((value, "input"))
    return refs


class Installer:
    def __init__(self, sources, force, dry_run):
        self.sources = sources
        self.force = force
        self.dry_run = dry_run
        self.errors = []

    def _install(self, name, dest_dir, what, install_absolute=False):
        """Install `name` into dest_dir; returns the installed (or existing) path, or None.
        An absolute `name` is only checked, unless install_absolute: then a missing file is
        installed at that path from the sources."""
        p = Path(os.path.expandvars(name)).expanduser()
        if p.is_absolute():
            if p.is_file() and not (install_absolute and self.force):
                print(f"  ok       {what} {p} (absolute path)")
                return p
            if not install_absolute:
                self.errors.append(f"{what} {p} does not exist (absolute path in the config: create it or use a name)")
                print(f"  MISSING  {self.errors[-1]}")
                return None
            dest = p
        else:
            dest = dest_dir / p
        if dest.is_file() and not self.force:
            print(f"  ok       {what} {dest} (kept)")
            return dest
        src = _find_source(p.name if p.is_absolute() else name, self.sources)
        if src is None:
            if dest.is_file():
                print(f"  ok       {what} {dest} (kept, no source to replace it)")
                return dest
            self.errors.append(f"{what} {name} not found in {[str(s) for s in self.sources]}; put it at {dest} or use --source")
            print(f"  MISSING  {self.errors[-1]}")
            return None
        action = "replace" if dest.is_file() else "install"
        print(f"  {action:<8} {what} {dest} <- {src}{' (dry run)' if self.dry_run else ''}")
        if not self.dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            os.chmod(dest, 0o755 if dest.suffix == ".sh" else 0o644)
        return src if self.dry_run else dest

    def install_job(self, job, paths):
        job_path = self._install(job, paths.jobs_dir, "job file")
        if job_path is None:
            return
        try:
            refs = _job_refs(job_path)
        except Exception as e:
            self.errors.append(f"cannot read job file {job_path}: {type(e).__name__}: {e}")
            print(f"  ERROR    {self.errors[-1]}")
            return
        for ref, kind in refs:
            if kind == "template":
                self._install(ref, paths.templates_dir, "template")
            else:
                self._install(ref, paths.root, "input", install_absolute=True)


def cmd_init(args):
    from pandaharvester.harvestermisc import globusiri_utils as gu

    gu.import_globusiri()
    from globusiri.paths import Paths

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        print("WARNING: running as root; GlobusIRI's tokens/ is 0700, so run this as the user harvester runs as", file=sys.stderr)

    settings = {}
    queue_config = args.queue_config or _default_queue_config()
    if queue_config and os.path.isfile(queue_config):
        print(f"queue config: {queue_config}")
        settings = _queue_settings(queue_config)
        if not settings:
            print("  no GlobusIRI queues (globusiri_work_dir/globusiri_job) in it")
    elif args.queue_config:
        sys.exit(f"queue config {args.queue_config} not found")
    else:
        print(f"queue config {queue_config} not found; using --work-dir/--job only")
    if args.work_dir:
        # --work-dir replaces the queue config's WORK_DIRs (their jobs go there)
        merged = {"config": None, "jobs": {}}
        for d in settings.values():
            merged["config"] = merged["config"] or d["config"]
            for job, queues in d["jobs"].items():
                merged["jobs"].setdefault(job, []).extend(queues)
        settings = {args.work_dir: merged}
    if not settings:
        settings = {None: {"config": None, "jobs": {}}}
    for job in args.job or []:
        for d in settings.values():
            d["jobs"].setdefault(job, []).append("--job")

    installer = Installer(_source_dirs(args.source), args.force, args.dry_run)
    if not installer.sources:
        print("WARNING: no example directory found (harvester GlobusIRI examples not installed); use --source", file=sys.stderr)
    for work_dir, d in settings.items():
        paths = Paths(work_dir) if work_dir else Paths()
        config_path = gu.default_config_path(d["config"])
        print(f"\nWORK_DIR {paths.root}" + ("" if work_dir else " (default: $GLOBUSIRI_WORK_DIR or GlobusIRI's)"))
        if args.dry_run:
            print(f"  init     {paths.root} (dry run)")
        else:
            try:
                gu.init_work_dir(work_dir, config_path)
                print(f"  init     {paths.root}")
            except Exception as e:
                installer.errors.append(f"cannot initialize {paths.root}: {type(e).__name__}: {e}")
                print(f"  ERROR    {installer.errors[-1]}")
                continue
        cfg = config_path or paths.default_config
        print(f"  {'ok' if Path(cfg).is_file() else 'MISSING':<8} sites.yaml {cfg}")
        if not Path(cfg).is_file() and not args.dry_run:
            installer.errors.append(f"sites.yaml {cfg} does not exist")
        for job, queues in sorted(d["jobs"].items()):
            print(f" job {job} (queues: {', '.join(sorted(set(queues)))})")
            installer.install_job(job, paths)

    if installer.errors:
        print(f"\n{len(installer.errors)} problem(s):", file=sys.stderr)
        for e in installer.errors:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print("\ndone" + (" (dry run, nothing changed)" if args.dry_run else ""))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="globusiri-harvester", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser(
        "init",
        help="initialize the GlobusIRI WORK_DIR(s) and install the queues' job files and templates",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--queue-config", help="harvester queue config JSON (default: [qconf] configFile of panda_harvester.cfg)")
    p.add_argument("--work-dir", help="WORK_DIR to set up instead of the queue config's globusiri_work_dir")
    p.add_argument("--job", action="append", help="also install this job file (repeatable), e.g. perlmutter_push_job.yaml")
    p.add_argument("--source", action="append", help="directory with job files and templates, searched first (repeatable)")
    p.add_argument("--force", action="store_true", help="replace existing job files and templates")
    p.add_argument("--dry-run", action="store_true", help="show what would be done")
    p.set_defaults(func=cmd_init)
    args = parser.parse_args(argv)
    _setup_harvester_env()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
