"""Durable model-selection policy shared by clients of one Subagents MCP instance."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from subcontractor.state_store import RunStore

    # Launchable "provider/model" IDs reported by OpenCode, each mapped to the
    # reasoning variants it advertises (used to validate "#variant" suffixes).
    type ModelCatalogue = Mapping[str, frozenset[str]]

_MODEL_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}/"
    r"[A-Za-z0-9][A-Za-z0-9_./+-]{0,127}"
    r"(?:#[A-Za-z0-9_.-]{1,64})?"
)
_MAX_ALLOWED_MODELS = 64
_MUSE_FALLBACK = "opencode-go/muse-spark-1.3-contributor"
# "allowlist": only the curated allowed_models may be launched.
# "catalogue": the curated list plus any enabled model OpenCode reports for a
# connected provider (still bounded by an optional host ceiling).
MODEL_ACCESS_MODES = ("allowlist", "catalogue")


def validate_model_access(mode: str) -> str:
    """Accept only a known model access mode."""
    if mode not in MODEL_ACCESS_MODES:
        message = f"model_access must be one of {', '.join(MODEL_ACCESS_MODES)}"
        raise ValueError(message)
    return mode


def validate_model(model: str) -> str:
    """Accept only bounded provider/model[#variant] IDs, not arbitrary input."""
    if _MODEL_RE.fullmatch(model) is None:
        message = "model must use provider/model[#variant] syntax (max 256 chars)"
        raise ValueError(message)
    return model


def model_body(model: str) -> dict[str, str]:
    """Build OpenCode's native model reference from a validated model ID."""
    provider, _, suffix = validate_model(model).partition("/")
    name, _, variant = suffix.partition("#")
    result = {"providerID": provider, "id": name}
    if variant:
        result["variant"] = variant
    return result


def _normalize_models(items: Iterable[str]) -> tuple[str, ...]:
    values = sorted({validate_model(value) for value in items})
    if not values or len(values) > _MAX_ALLOWED_MODELS:
        message = "allowed_models must contain between 1 and 64 unique models"
        raise ValueError(message)
    return tuple(values)


class ModelPolicy:
    """Persistent allowlist, default and revision (never retroactive to runs)."""

    def __init__(  # noqa: PLR0913 - trusted seed configuration
        self,
        store: RunStore | None,
        default_model: str,
        allowed_models: Iterable[str] | None = None,
        ceiling: Iterable[str] | None = None,
        fallback_models: Iterable[str] | None = None,
        *,
        model_access: str = "allowlist",
    ) -> None:
        """Load a saved policy or initialise it from trusted server configuration."""
        self._store = store
        self.model_access = validate_model_access(model_access)
        self.ceiling = _normalize_models(ceiling) if ceiling else None
        initial = _normalize_models(
            allowed_models if allowed_models is not None else [default_model]
        )
        default_model = validate_model(default_model)
        self.allowed = initial
        self.warning: str | None = None
        if default_model not in initial:
            self.warning = (
                "Configured initial model is outside the effective allowlist; "
                "using the first permitted model."
            )
        self.default = default_model if default_model in initial else initial[0]
        self.fallbacks = self._fallbacks(
            list(fallback_models)
            if fallback_models is not None
            else [_MUSE_FALLBACK]
            if _MUSE_FALLBACK in initial and self.default != _MUSE_FALLBACK
            else []
        )
        self.revision = 0
        saved = store.get_setting("model_policy") if store else None
        self._legacy_note: str | None = None
        if saved is not None:
            self._restore(saved)
            self.warning = self._legacy_note
        if self.ceiling is not None and not set(self.allowed).issubset(self.ceiling):
            # An operator tightening the immutable ceiling should not brick
            # the MCP on restart. Keep the DB intact, but only activate models
            # inside that ceiling until explicitly reconfigured.
            filtered = tuple(item for item in self.allowed if item in self.ceiling)
            self.allowed = filtered or self.ceiling
            if self.default not in self.allowed:
                self.default = (
                    default_model if default_model in self.allowed else self.allowed[0]
                )
            self.fallbacks = tuple(
                item
                for item in self.fallbacks
                if item != self.default and item in self.allowed
            )
            self.warning = (
                "Saved models exceeded the host ceiling; a restricted "
                "runtime policy is active. Use configure_models to save it."
            )
        self._enforce(self.allowed, self.default, self.fallbacks)

    @staticmethod
    def _fallbacks(values: Iterable[str]) -> tuple[str, ...]:
        items = tuple(validate_model(v) for v in values)
        if len(items) > _MAX_ALLOWED_MODELS or len(set(items)) != len(items):
            message = "fallback_models must contain at most 64 unique models"
            raise ValueError(message)
        return items

    def _enforce(
        self,
        allowed: tuple[str, ...],
        default: str,
        fallbacks: tuple[str, ...],
    ) -> None:
        if default not in allowed:
            message = "default model must belong to allowed_models"
            raise ValueError(message)
        if default in fallbacks or not set(fallbacks).issubset(allowed):
            message = "fallback_models must be allowed and exclude the default model"
            raise ValueError(message)
        if self.ceiling is not None and not set(allowed).issubset(self.ceiling):
            message = "model is outside the host-configured model ceiling"
            raise ValueError(message)

    def _restore(self, data: dict[str, Any]) -> None:
        from typing import cast  # noqa: PLC0415 - JSON data has dynamic shape

        version = data.get("schema_version")
        rev = data.get("revision")
        allowed = data.get("allowed_models")
        default = data.get("default_model")
        fallback_raw: object = data.get("fallback_models", list(self.fallbacks))
        access_raw: object = data.get("model_access", self.model_access)
        if (
            type(version) is not int
            or version not in {1, 2}
            or not isinstance(access_raw, str)
            or type(rev) is not int
            or rev < 0
            or not isinstance(allowed, list)
            or not all(isinstance(x, str) for x in cast("list[object]", allowed))
            or not isinstance(default, str)
            or not isinstance(fallback_raw, list)
            or not all(isinstance(x, str) for x in cast("list[object]", fallback_raw))
        ):
            message = "invalid persisted model policy"
            raise ValueError(message)
        self.allowed = _normalize_models(cast("list[str]", allowed))
        self.default = validate_model(default)
        self.fallbacks = self._fallbacks(cast("list[str]", fallback_raw))
        if version == 1:
            # A curated v1 policy predates access modes. Never widen it
            # silently on upgrade; the operator can opt in explicitly.
            self.model_access = "allowlist"
            self._legacy_note = (
                "Saved policy predates catalogue access and stays allowlist-only; "
                'use configure_models(model_access="catalogue") to widen it.'
            )
        else:
            self.model_access = validate_model_access(access_raw)
        self.revision = rev

    def as_dict(self) -> dict[str, Any]:
        """Describe current configured policy without exposing credentials."""
        return {
            "default_model": self.default,
            "model_access": self.model_access,
            "allowed_models": list(self.allowed),
            "fallback_models": list(self.fallbacks),
            "revision": self.revision,
            "host_ceiling": list(self.ceiling) if self.ceiling is not None else None,
            "warning": self.warning,
        }

    def candidate(self, requested: str | None, agent_model: str | None = None) -> str:
        """Return the model a selection would resolve to, before permission checks."""
        return validate_model(requested or agent_model or self.default)

    def _allowlisted_variant(self, model: str) -> bool:
        """Whether ``model`` is a variant of an allowlisted base model."""
        base, _, variant = model.partition("#")
        return bool(variant) and base in self.allowed

    def needs_catalogue(self, model: str) -> bool:
        """Whether permitting ``model`` depends on OpenCode's live catalogue."""
        if model in self.allowed:
            return False
        return self.model_access == "catalogue" or self._allowlisted_variant(model)

    def could_permit(self, model: str) -> bool:
        """Whether ``model`` is allowed, provided OpenCode advertises it.

        Needs no catalogue. The catalogue only confirms that OpenCode knows a
        model; where OpenCode itself resolves the name (a compaction model), a
        name it does not know is never used.
        """
        if model in self.allowed or self._allowlisted_variant(model):
            return True
        if self.model_access != "catalogue":
            return False
        base = model.partition("#")[0]
        return self.ceiling is None or bool({model, base} & set(self.ceiling))

    def permits(self, model: str, catalogue: ModelCatalogue | None = None) -> bool:
        """Whether ``model`` may be launched under the current policy."""
        if model in self.allowed:
            return True
        if catalogue is None:
            return False
        if self.model_access != "catalogue" and not self._allowlisted_variant(model):
            return False
        base, _, variant = model.partition("#")
        # A ceiling or allowlist entry for a base model approves the variants
        # OpenCode advertises for it.
        if self.ceiling is not None and not {model, base} & set(self.ceiling):
            return False
        variants = catalogue.get(base)
        return variants is not None and (not variant or variant in variants)

    def select(
        self,
        requested: str | None,
        agent_model: str | None = None,
        catalogue: ModelCatalogue | None = None,
    ) -> str:
        """Choose explicit model, then profile model, then configured default."""
        selected = self.candidate(requested, agent_model)
        if self.permits(selected, catalogue):
            return selected
        if self.model_access == "catalogue":
            if catalogue is None:
                message = (
                    f"model {selected!r} is not in allowed_models and OpenCode's "
                    "model catalogue is unavailable to verify it"
                )
            elif self.ceiling is not None and not {
                selected,
                selected.partition("#")[0],
            } & set(self.ceiling):
                message = f"model {selected!r} is outside the host model ceiling"
            else:
                message = (
                    f"model {selected!r} is not reported by OpenCode's connected "
                    "providers (or the variant is unknown); use find_models"
                )
        elif self._allowlisted_variant(selected):
            message = (
                f"variant of model {selected!r} is not advertised by OpenCode"
                if catalogue is not None
                else (
                    f"model {selected!r} is a variant of an allowed model, but "
                    "OpenCode's model catalogue is unavailable to verify it"
                )
            )
        else:
            message = (
                f"model {selected!r} is not allowed; "
                "use list_models and configure_models to select an approved one"
            )
        raise ValueError(message)

    def configure(  # noqa: PLR0913 - each policy field is independently optional
        self,
        *,
        allowed_models: list[str] | None = None,
        add_models: list[str] | None = None,
        remove_models: list[str] | None = None,
        default_model: str | None = None,
        fallback_models: list[str] | None = None,
        model_access: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Atomically replace the policy, rejecting stale concurrent updates.

        ``add_models``/``remove_models`` edit the allowlist (after an optional
        full ``allowed_models`` replacement) without resending the whole list.
        """
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 0
        ):
            message = "expected_revision must be a non-negative integer"
            raise ValueError(message)
        if expected_revision is not None and expected_revision != self.revision:
            message = (
                f"stale configuration revision: expected {expected_revision}, "
                f"current {self.revision}"
            )
            raise ValueError(message)
        allowed_seed = list(
            allowed_models if allowed_models is not None else self.allowed
        )
        removed = {validate_model(item) for item in remove_models or []}
        allowed = _normalize_models(
            [
                *(item for item in allowed_seed if item not in removed),
                *(validate_model(item) for item in add_models or []),
            ]
        )
        access = validate_model_access(model_access or self.model_access)
        default = validate_model(default_model or self.default)
        if fallback_models is not None:
            fallbacks = self._fallbacks(fallback_models)
        else:
            candidates = [
                item for item in self.fallbacks if item != default and item in allowed
            ]
            # A user choosing the old fallback as the new default should
            # normally retain the previous default as their first alternative.
            if (
                default != self.default
                and self.default in allowed
                and self.default not in candidates
            ):
                candidates.insert(0, self.default)
            fallbacks = self._fallbacks(candidates)
        self._enforce(allowed, default, fallbacks)
        new_revision = self.revision + 1
        if self._store is not None:
            self._store.set_setting(
                "model_policy",
                {
                    # Allowlist policies keep the v1 shape so an older release
                    # can still start after a rollback; catalogue needs v2.
                    "schema_version": 1 if access == "allowlist" else 2,
                    "revision": new_revision,
                    **({} if access == "allowlist" else {"model_access": access}),
                    "default_model": default,
                    "allowed_models": list(allowed),
                    "fallback_models": list(fallbacks),
                },
            )
        self.allowed = allowed
        self.default = default
        self.fallbacks = fallbacks
        self.model_access = access
        self.revision = new_revision
        self.warning = None
        return self.as_dict()
