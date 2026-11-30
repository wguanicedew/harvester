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
    renew_credential: renews the tokens of the kinds that were invalid, then validates again.
    Each token is renewed according to ``token_source``:

    * refresh: refresh token -> access token on this host (never prompts), optionally uploading
      it to PanDA. A missing refresh token needs a manual ``globusiri <kind> login``.
    * panda: download the access token from its PanDA user secret (panda_secret_key in
      sites.yaml). For a harvester host without refresh tokens: ``globusiri <kind> login`` and
      ``globusiri <kind> refresh --upload-to-panda`` (e.g. from cron) run elsewhere, e.g. on the
      HPC. No cron job is needed on the harvester host; this plugin replaces
      ``globusiri <kind> download_from_panda`` there.
    * auto (default): refresh if the token's refresh token file exists here, else panda.

    PanDA secrets are read and written through harvester's PanDA connection ([pandacon] URL and
    x509/OIDC credentials); PanDA user secrets belong to the identity that authenticates, so
    the tokens must be uploaded by the same PanDA identity harvester uses.

    Parameters (credmanager pluginConfigs in panda_harvester.cfg, or a queue's "credmanagers"):
      globusiri_work_dir     GlobusIRI WORK_DIR (default: $GLOBUSIRI_WORK_DIR)
      globusiri_config       sites.yaml path (default: as for the submitter)
      globusiri_sites        sites to check, list or comma-separated (default: all in sites.yaml)
      globusiri_site         one site (same as globusiri_sites: [site])
      kinds                  token kinds, list or comma-separated (default: iri,https,e2e)
      token_source           auto | refresh | panda (default: auto; see above)
      min_lifetime           renew tokens that expire within this, e.g. "6h" or seconds
                             (default: defaults.refresh_min_lifetime in sites.yaml); keep it
                             longer than the credmanager sleepTime
      offline                only check the token files, no remote calls (default: false)
      strict                 warnings (e.g. token file readable by others) also fail (default: false)
      upload_to_panda        upload refreshed tokens to their PanDA secrets (default: false), through
                             harvester's PanDA connection ([pandacon] URL and x509/OIDC credentials),
                             so they are secrets of harvester's PanDA identity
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
        self.token_source = (getattr(self, "token_source", None) or "auto").lower()
        if self.token_source not in ("auto", "refresh", "panda"):
            raise ValueError(f"unknown token_source '{self.token_source}'; must be auto, refresh or panda")
        # token kinds found invalid by the last check_credential, refreshed by renew_credential
        self._bad_kinds = set(self.kinds)
        self._last_error = ""
        # notes on downloaded tokens (e.g. a PanDA secret without expiry), added to renewal errors
        self._renew_notes = []
        # the credmanager agent's execute_monit reports check_credential_lifetime keyed by outCertFile.
        # The tokens belong to the GlobusIRI site(s) (iri per facility, https per site, e2e), not to
        # the queue: key by site, so queues of one site share a key and each site has its own
        if not getattr(self, "outCertFile", None):
            self.outCertFile = f"globusiri:{','.join(sorted(self.sites)) if self.sites else 'all_sites'}"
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

    def _source(self, mgr):
        if self.token_source != "auto":
            return self.token_source
        return "refresh" if mgr.refresh_file and mgr.refresh_file.is_file() else "panda"

    def _renew_one(self, mgr, log):
        """Renew one token (one facility, site or the e2e token). Returns an error string or None."""
        label = f"{mgr.kind} token of {mgr.name or 'e2e'}" if mgr.kind != "e2e" else "e2e token"
        source = self._source(mgr)
        try:
            if source == "refresh":
                # min_lifetime=0: refresh now, the check found the token not usable
                r = mgr.refresh(min_lifetime=0, upload_to_panda=self.upload_to_panda)
                log.info(f"refreshed {label}: {r.reason}, uploaded to PanDA={r.uploaded}")
            else:
                data = mgr.download_from_panda()
                exp = data.get("expires_at")
                if exp:
                    log.info(f"downloaded {label} from PanDA secret {mgr.panda_secret_key}: expires in {(float(exp) - time.time()) / 3600:.1f}h")
                else:
                    # `globusiri <kind> refresh --upload-to-panda` always stores expires_at
                    note = (
                        f"PanDA secret {mgr.panda_secret_key} of the {label} has no expires_at, so it was not uploaded "
                        f"by `{mgr.fix('refresh')} --upload-to-panda` with harvester's PanDA identity (old or manual "
                        "upload, or another format); re-upload it from the host with the refresh token"
                    )
                    log.warning(note)
                    self._renew_notes.append(note)
            return None
        except Exception as e:
            err = f"failed to renew {label} ({source}): {type(e).__name__}: {e}"
            log.error(err)
            return err

    # renew the invalid tokens, then check again
    def renew_credential(self):
        main_log = self.make_logger(_logger, f"config={getattr(self, 'setup_name', None)}", method_name="renew_credential")
        kinds = [k for k in self.kinds if k in self._bad_kinds] or list(self.kinds)
        errors = []
        self._renew_notes = []
        for kind in kinds:
            try:
                for site, all_sites in self._targets(kind):
                    for mgr in self.g.token_managers(kind, site, all_sites=all_sites):
                        err = self._renew_one(mgr, main_log)
                        if err:
                            errors.append(err)
            except Exception as e:
                errors.append(f"{kind}: {type(e).__name__}: {e}")
                main_log.error(f"failed to renew {kind} tokens: {type(e).__name__}: {e}")
        if self.check_credential():
            return True, ""
        if self._renew_notes:
            self._last_error += "; " + "; ".join(self._renew_notes)
        elif not errors and self.token_source != "refresh":
            # downloaded fine but still not valid: the copy in PanDA is old too
            self._last_error += "; is the token still refreshed and uploaded to PanDA where its refresh token is?"
        return False, "; ".join(errors + [self._last_error]) if errors else self._last_error
