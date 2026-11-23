import time

from pandaharvester.harvestercore import core_utils
from pandaharvester.harvestermisc import globusiri_utils as gu

from .base_cred_manager import BaseCredManager

# logger
_logger = core_utils.setup_logger("globusiri_cred_manager")

_KINDS = ("iri", "https", "e2e")


def _as_list(val):
    if val is None or val == "":
        return None
    if isinstance(val, str):
        return [v.strip() for v in val.split(",") if v.strip()]
    return list(val)


def _as_bool(val, default=False):
    if val is None:
        return default
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


# credential manager for the GlobusIRI tokens (IRI, Globus HTTPS, Globus E2E Transfer)
class GlobusIriCredManager(BaseCredManager):
    """Validate and refresh the GlobusIRI tokens once per credmanager cycle, so the GlobusIRI
    submitter, preparator and stager do not validate them in every run (their
    globusiri_validate defaults to false).

    check_credential: ``GlobusIRI.validate()`` on the selected sites and token kinds (live
    checks of the IRI API, the HTTPS collection and the E2E endpoints unless ``offline``).
    The credential is invalid if a check fails, or if a token file is missing, has an unknown
    expiry or expires within ``min_lifetime``.
    renew_credential: ``GlobusIRI.refresh()`` (refresh token -> access token, never prompts) for
    the token kinds that were invalid, optionally uploading them to PanDA, then validates again.
    A missing refresh token needs a manual ``globusiri <kind> login``.

    Parameters (credmanager pluginConfigs in panda_harvester.cfg, or a queue's "credmanagers"):
      globusiri_work_dir     GlobusIRI WORK_DIR (default: $GLOBUSIRI_WORK_DIR)
      globusiri_config       sites.yaml path (default: as for the submitter)
      globusiri_sites        sites to check, list or comma-separated (default: all in sites.yaml)
      globusiri_site         one site (same as globusiri_sites: [site])
      kinds                  token kinds, list or comma-separated (default: iri,https,e2e)
      min_lifetime           refresh tokens that expire within this, e.g. "6h" or seconds
                             (default: defaults.refresh_min_lifetime in sites.yaml)
      offline                only check the token files, no remote calls (default: false)
      strict                 warnings (e.g. token file readable by others) also fail (default: false)
      upload_to_panda        upload refreshed tokens to their PanDA secrets (default: false)
    """

    def __init__(self, **kwarg):
        BaseCredManager.__init__(self, **kwarg)
        self.globusiri_work_dir = getattr(self, "globusiri_work_dir", None)
        self.globusiri_config = getattr(self, "globusiri_config", None)
        self.sites = _as_list(getattr(self, "globusiri_sites", None)) or _as_list(getattr(self, "globusiri_site", None))
        self.kinds = _as_list(getattr(self, "kinds", None)) or list(_KINDS)
        bad = [k for k in self.kinds if k not in _KINDS]
        if bad:
            raise ValueError(f"unknown GlobusIRI token kinds {bad}; known: {list(_KINDS)}")
        self.min_lifetime = getattr(self, "min_lifetime", None)
        self.offline = _as_bool(getattr(self, "offline", None))
        self.strict = _as_bool(getattr(self, "strict", None))
        self.upload_to_panda = _as_bool(getattr(self, "upload_to_panda", None))
        # token kinds found invalid by the last check_credential, refreshed by renew_credential
        self._bad_kinds = set(self.kinds)
        self._last_error = ""
        gu.import_globusiri()
        self.g = gu.get_globusiri(self.globusiri_work_dir, self.globusiri_config)

    def _site_objs(self):
        cfg = self.g.config
        return [cfg.site(s) for s in self.sites] if self.sites else list(cfg.sites.values())

    def _targets(self, kind):
        """[(site, all_sites)] arguments of GlobusIRI.refresh/token_status for a token kind."""
        sites = self._site_objs()
        if kind == "e2e":
            return [(None, False)] if any(s.has_e2e for s in sites) else []
        if not self.sites:
            return [(None, True)]
        out, facilities = [], set()
        for s in sites:
            if kind == "iri":
                if s.facility in facilities:
                    continue
                facilities.add(s.facility)
            elif not s.has_https:
                continue
            out.append((s.name, False))
        return out

    # check credential lifetime for monitoring/alerting purposes: the shortest one, in hours
    def check_credential_lifetime(self):
        main_log = self.make_logger(_logger, f"config={getattr(self, 'setup_name', None)}", method_name="check_credential_lifetime")
        lifetime = None
        try:
            for kind in self.kinds:
                for site, all_sites in self._targets(kind):
                    for r in self.g.token_status(kind, site, all_sites=all_sites, raise_errors=False):
                        if not r.ok or r.result.expires_at is None:
                            main_log.debug(f"{kind} {r.target}: no expiry ({r.error})")
                            continue
                        hours = (r.result.expires_at - time.time()) / 3600
                        lifetime = hours if lifetime is None else min(lifetime, hours)
        except Exception:
            core_utils.dump_error_message(main_log)
        main_log.debug(f"returning lifetime (in hour) {lifetime}")
        return lifetime

    # check credential
    def check_credential(self):
        main_log = self.make_logger(_logger, f"config={getattr(self, 'setup_name', None)}", method_name="check_credential")
        from globusiri.validate import FAIL, OK, SKIP, WARN

        try:
            checks = self.g.validate(self.sites, kinds=self.kinds, offline=self.offline, min_lifetime=self.min_lifetime)
        except Exception as e:
            self._bad_kinds = set(self.kinds)
            self._last_error = f"GlobusIRI validate failed: {type(e).__name__}: {e}"
            main_log.error(self._last_error)
            return False
        bad_status = (FAIL, WARN) if self.strict else (FAIL,)
        bad_kinds, errors = set(), []
        for c in checks:
            # a token file that is missing, expired, expiring within min_lifetime or of unknown expiry
            # is refreshed even when that is only a warning
            needs_refresh = c.check == "token file" and c.status not in (OK, SKIP)
            if c.status in bad_status or needs_refresh:
                bad_kinds.add(c.kind)
                errors.append(f"{c.site} {c.kind} {c.check}: {c.status} {c.detail_with_fix}")
                main_log.warning(errors[-1])
            elif c.status != OK:
                main_log.debug(f"{c.site} {c.kind} {c.check}: {c.status} {c.detail_with_fix}")
        self._bad_kinds = bad_kinds
        self._last_error = "; ".join(errors)
        if bad_kinds:
            return False
        main_log.debug(f"GlobusIRI tokens valid: kinds={self.kinds} sites={self.sites or 'all'}")
        return True

    # refresh the invalid tokens, then check again
    def renew_credential(self):
        main_log = self.make_logger(_logger, f"config={getattr(self, 'setup_name', None)}", method_name="renew_credential")
        kinds = [k for k in self.kinds if k in self._bad_kinds] or list(self.kinds)
        errors = []
        for kind in kinds:
            try:
                for site, all_sites in self._targets(kind):
                    # min_lifetime=0: refresh now, the check found the token not usable
                    results = self.g.refresh(
                        kind, site, all_sites=all_sites, min_lifetime=0, upload_to_panda=self.upload_to_panda, raise_errors=False
                    )
                    for r in results:
                        if r.ok:
                            main_log.info(f"refreshed {kind} token of {r.target}: {r.result.reason}, uploaded to PanDA={r.result.uploaded}")
                        else:
                            errors.append(f"{kind} {r.target}: {r.error}")
                            main_log.error(f"failed to refresh {kind} token of {r.target}: {r.error}")
            except Exception as e:
                errors.append(f"{kind}: {type(e).__name__}: {e}")
                main_log.error(f"failed to refresh {kind} tokens: {type(e).__name__}: {e}")
        if self.check_credential():
            return True, ""
        return False, "; ".join(errors + [self._last_error]) if errors else self._last_error
