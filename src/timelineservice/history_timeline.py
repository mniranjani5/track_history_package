"""Audit Trail Service

Generic audit trail and timeline tracking library.
Can be used by any module to log and retrieve a cumulative action history
for any entity (documents, records, assets, etc.) using the common
`public.history` table.

Column mapping (public.history):
    tenant        -- owning organisation / tenant code
    hist_cat      -- action category: 'Create' | 'Add' | 'Modify' | 'Delete'
    hist_key      -- entity identifier (stored as string)
    hist_ts       -- timestamp of the history entry
    hist_user     -- user code who performed the action
    hist_title    -- action name / event type
    hist_text     -- cumulative timeline JSON (entire timeline stored per row)
    crt_by_user   -- audit: created by
    upd_by_user   -- audit: last updated by
    crt_by_ts     -- audit: creation timestamp
    upd_by_ts     -- audit: last update timestamp

Usage example::

    from bps.common.audit_service import log_action, get_timeline

    log_action(
        entity_id='42',
        org_cd='acme',
        user_code='jdoe',
        action='ORDER_PLACED',
        status_before='PENDING',
        status_after='ACTIVE',
        created_by_display='Jane Doe',
        action_details={'order_ref': 'ORD-001'}
    )
"""

import json
import os
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional


_db_process: Optional[Callable[..., Dict[str, Any]]] = None
log = logging.getLogger(__name__)
if not log.handlers:
    log.addHandler(logging.NullHandler())


def configure_runtime(
    db_process: Optional[Callable[..., Dict[str, Any]]] = None,
    logger_obj: Optional[Any] = None,
) -> None:
    """Configure runtime dependencies for package portability.

    Args:
        db_process: Function with signature like:
            db_process(action, query, params, max_rows) -> dict
        logger_obj: Logger or logger provider with get_logger(name).
    """
    global _db_process, log

    if db_process is not None:
        _db_process = db_process

    if logger_obj is not None:
        if hasattr(logger_obj, 'get_logger'):
            log = logger_obj.get_logger(__name__)
        else:
            log = logger_obj


def _ensure_db_process() -> Callable[..., Dict[str, Any]]:
    if _db_process is None:
        raise RuntimeError(
            'db_process is not configured. Call configure_runtime(db_process=...) '
            'before using TimelineService methods that access the database.'
        )
    return _db_process


class TimelineService:
    """Generic audit trail service backed by the common public.history table."""

    # History table
    HISTORY_TABLE = 'public.history'
    _provider = ''

    # hist_cat values (must be configured from constants file)
    HIST_CAT_CREATE = ''
    HIST_CAT_MODIFY = ''
    HIST_CAT_ADD = ''
    HIST_CAT_DELETE = ''

    # ------------------------------------------------------------------ #
    # Internal helpers                                                     #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _get_current_timestamp() -> int:
        """Return current UTC time as Unix milliseconds."""
        return int(datetime.now(timezone.utc).timestamp() * 1000)

    @staticmethod
    def _get_request_guid(entity_id: str, action: str) -> str:
        """Generate a unique request GUID for the timeline."""
        import uuid
        return f"REQUEST_{uuid.uuid4()}"

    @staticmethod
    def _normalize_status(status: str) -> str:
        """Upper-case a status string for consistent storage.

        Override or extend this in your own service layer if you need
        a custom status vocabulary.
        """
        return status.upper() if status else ''

    @staticmethod
    def _derive_hist_cat(action: str, create_actions: set, add_actions: set,
                         delete_actions: set) -> str:
        """Map an action name to a hist_cat value.

        Args:
            action:         Action name string.
            create_actions: Set of action names treated as 'Create'.
            add_actions:    Set of action names treated as 'Add'.
            delete_actions: Set of action names treated as 'Delete'.

        Returns:
            One of 'Create', 'Add', 'Delete', or 'Modify'.
        """
        if action in create_actions:
            return TimelineService.HIST_CAT_CREATE
        if action in add_actions:
            return TimelineService.HIST_CAT_ADD
        if action in delete_actions:
            return TimelineService.HIST_CAT_DELETE
        return TimelineService.HIST_CAT_MODIFY

    @staticmethod
    def _flatten_entry_details(entry: Dict[str, Any]) -> Dict[str, Any]:
        """Copy `details` keys to the root timeline entry when safe.

        Keeps the original `details` object for backward compatibility.
        Existing root keys are not overwritten.
        """
        if not isinstance(entry, dict):
            return entry

        details = entry.get('details')
        if not isinstance(details, dict):
            return entry

        for key, value in details.items():
            if key not in entry:
                entry[key] = value
        return entry

    @staticmethod
    def _normalize_timeline_entries(timeline: Dict[str, Any]) -> Dict[str, Any]:
        """Ensure timeline payload shape and flatten status entry details."""
        if not isinstance(timeline, dict):
            return timeline

        status_timeline = timeline.get('status_timeline')
        if not isinstance(status_timeline, list):
            timeline['status_timeline'] = []
            return timeline

        normalized = []
        for entry in status_timeline:
            if isinstance(entry, dict):
                normalized.append(
                    TimelineService._flatten_entry_details(entry))
            else:
                normalized.append(entry)

        timeline['status_timeline'] = normalized
        return timeline

    @classmethod
    def configure_provider(cls, provider: Optional[str] = None) -> None:
        """Configure timeline provider label used in response payloads."""
        cls._provider = str(provider).strip() if provider is not None else ''

    @classmethod
    def get_provider(cls) -> str:
        """Return the configured provider label."""
        return cls._provider

    @classmethod
    def configure_hist_categories(cls, hist_categories: Optional[Dict[str, Any]] = None) -> None:
        """Configure hist_cat labels for the current project.

        Args:
            hist_categories: Optional mapping with keys:
                create, modify, add, delete
        """
        mapping = {}
        if isinstance(hist_categories, dict):
            for key in ('create', 'modify', 'add', 'delete'):
                value = hist_categories.get(key)
                mapping[key] = str(value).strip() if value is not None else ''
        else:
            mapping = {'create': '', 'modify': '', 'add': '', 'delete': ''}

        cls.HIST_CAT_CREATE = mapping['create']
        cls.HIST_CAT_MODIFY = mapping['modify']
        cls.HIST_CAT_ADD = mapping['add']
        cls.HIST_CAT_DELETE = mapping['delete']

    # ------------------------------------------------------------------ #
    # Core methods                                                         #
    # ------------------------------------------------------------------ #

    @staticmethod
    def get_or_create_timeline(
        entity_id: str,
        org_cd: str,
        initial_data: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Retrieve the latest timeline for an entity, or create a blank one.

        Args:
            entity_id:    Unique identifier for the entity (stored in hist_key).
            org_cd:       Tenant / organisation code.
            initial_data: Optional seed data for a brand-new timeline's
                          timeline_item field.

        Returns:
            Timeline dict with keys: entity_id, request_guid, created_at,
            current_status, provider, status_timeline, timeline_item.
        """
        params = {'tenant': org_cd, 'hist_key': str(entity_id)}
        result = _ensure_db_process()(
            'read',
            f'''SELECT hist_text FROM {TimelineService.HISTORY_TABLE}
               WHERE tenant = %(tenant)s AND hist_key = %(hist_key)s
               ORDER BY hist_ts DESC LIMIT 1''',
            params,
            1
        )

        if result and result.get('data'):
            hist_text = result['data'].get('hist_text')
            if hist_text:
                timeline = json.loads(hist_text) if isinstance(
                    hist_text, str) else hist_text
                if isinstance(timeline, dict) and timeline.get('status_timeline') is not None:
                    return TimelineService._normalize_timeline_entries(timeline)

        # Brand-new timeline
        return {
            'entity_id': entity_id,
            'request_guid': TimelineService._get_request_guid(entity_id, 'initialize'),
            'created_at': TimelineService._get_current_timestamp(),
            'current_status': '',
            'provider': TimelineService.get_provider(),
            'status_timeline': [],
            'timeline_item': initial_data or {}
        }

    @staticmethod
    def log_action(
        entity_id: str,
        org_cd: str,
        user_code: str,
        action: str,
        hist_cat: Optional[str] = None,
        status_before: Optional[str] = None,
        status_after: Optional[str] = None,
        created_by_display: str = 'System',
        action_details: Optional[Dict[str, Any]] = None,
        entity_data: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Append an action to the entity's timeline and persist it.

        Args:
            entity_id:          Identifier of the entity being audited.
            org_cd:             Tenant / organisation code.
            user_code:          Code of the user performing the action.
            action:             Action name (stored in hist_title).
            hist_cat:           History category – one of the HIST_CAT_* constants.
                                When omitted, uses configured HIST_CAT_MODIFY.
            status_before:      Entity status before the action (optional).
            status_after:       Entity status after the action (optional).
            created_by_display: Human-readable display name of the actor.
            action_details:     Dict of action-specific metadata (optional).
            entity_data:        Current state of the entity; merged into
                                timeline_item (optional).

        Returns:
            Updated timeline dict, or empty dict on error.
        """
        try:
            timeline = TimelineService.get_or_create_timeline(
                entity_id, org_cd, entity_data)

            resolved_hist_cat = str(hist_cat).strip(
            ) if hist_cat is not None else ''
            if not resolved_hist_cat:
                resolved_hist_cat = TimelineService.HIST_CAT_MODIFY
            if not resolved_hist_cat:
                raise ValueError(
                    'hist_cat is not configured. Set hist_categories in '
                    'config/timeline-domain-constants.json or pass hist_cat explicitly.'
                )

            existing_status = timeline.get('current_status') if isinstance(
                timeline, dict) else None
            status_before_source = status_before if status_before else existing_status
            status_before_norm = TimelineService._normalize_status(
                status_before_source) if status_before_source else None
            status_after_norm = TimelineService._normalize_status(
                status_after) if status_after else None

            if status_after_norm:
                timeline['current_status'] = status_after_norm

            entry = {
                'status': action,
                'timestamp': TimelineService._get_current_timestamp(),
                'created_by_user_id': user_code,
                'created_by_display_name': created_by_display,
                'old_value': status_before_norm,
                'new_value': status_after_norm,
            }
            if action_details:
                entry['details'] = action_details

            entry = TimelineService._flatten_entry_details(entry)

            timeline['status_timeline'].append(entry)

            if entity_data:
                timeline['timeline_item'].update(entity_data)

            now = datetime.now()
            history_params = {
                'tenant':      org_cd,
                'hist_cat':    resolved_hist_cat,
                'hist_key':    str(entity_id),
                'hist_ts':     now,
                'hist_user':   user_code,
                'hist_title':  action,
                'hist_text':   json.dumps(timeline),
                'crt_by_user': user_code,
                'upd_by_user': user_code,
                'crt_by_ts':   now,
                'upd_by_ts':   now,
            }

            result = _ensure_db_process()(
                'create',
                f'''INSERT INTO {TimelineService.HISTORY_TABLE}
                   (tenant, hist_cat, hist_key, hist_ts, hist_user, hist_title, hist_text,
                    crt_by_user, upd_by_user, crt_by_ts, upd_by_ts)
                   VALUES (%(tenant)s, %(hist_cat)s, %(hist_key)s, %(hist_ts)s, %(hist_user)s,
                           %(hist_title)s, %(hist_text)s, %(crt_by_user)s, %(upd_by_user)s,
                           %(crt_by_ts)s, %(upd_by_ts)s)''',
                history_params,
                1
            )

            if result.get('message', {}).get('status') != 'success':
                log.error(f"Failed to insert audit entry: {result}")

            return timeline

        except Exception as exc:
            log.error(f"Error logging audit action: {exc}", exc_info=True)
            return {}

    @staticmethod
    def get_timeline(entity_id: str, org_cd: str) -> Dict[str, Any]:
        """Retrieve the latest complete timeline for an entity.

        Args:
            entity_id: Entity identifier.
            org_cd:    Tenant / organisation code.

        Returns:
            Timeline dict, or a blank timeline if none exists.
        """
        try:
            params = {'tenant': org_cd, 'hist_key': str(entity_id)}
            result = _ensure_db_process()(
                'read',
                f'''SELECT hist_text FROM {TimelineService.HISTORY_TABLE}
                   WHERE tenant = %(tenant)s AND hist_key = %(hist_key)s
                   ORDER BY hist_ts DESC LIMIT 1''',
                params,
                1
            )

            if result and result.get('data'):
                hist_text = result['data'].get('hist_text')
                if hist_text:
                    timeline = json.loads(hist_text) if isinstance(
                        hist_text, str) else hist_text
                    if isinstance(timeline, dict) and timeline.get('status_timeline') is not None:
                        return TimelineService._normalize_timeline_entries(timeline)

            return {
                'entity_id': entity_id,
                'current_status': '',
                'provider': TimelineService.get_provider(),
                'status_timeline': [],
                'timeline_item': {}
            }

        except Exception as exc:
            log.error(f"Error retrieving timeline: {exc}", exc_info=True)
            return {}

    @staticmethod
    def get_all_actions(
        entity_id: str,
        org_cd: str,
        action_filter: Optional[List[str]] = None
    ) -> List[Dict[str, Any]]:
        """Return all audit entries for an entity, newest first.

        Args:
            entity_id:     Entity identifier.
            org_cd:        Tenant / organisation code.
            action_filter: Optional list of action names to include.

        Returns:
            List of action dicts with both the raw history columns and the
            derived response fields used by the API.
        """
        try:
            where_clause = 'WHERE tenant = %(tenant)s AND hist_key = %(hist_key)s'
            params: Dict[str, Any] = {
                'tenant':   org_cd,
                'hist_key': str(entity_id)
            }

            if action_filter:
                placeholders = ','.join(
                    f'%(action_{i})s' for i in range(len(action_filter)))
                where_clause += f' AND hist_title IN ({placeholders})'
                for i, act in enumerate(action_filter):
                    params[f'action_{i}'] = act

            result = _ensure_db_process()(
                'read',
                f'''SELECT tenant, hist_cat, hist_key, hist_ts, hist_user,
                           hist_title, hist_text, crt_by_user, upd_by_user,
                           crt_by_ts, upd_by_ts
                    FROM {TimelineService.HISTORY_TABLE}
                    {where_clause}
                    ORDER BY hist_ts DESC''',
                params,
                9999
            )

            data = result.get('data', [])
            if isinstance(data, dict):
                data = [data]

            rows = []
            for row in data:
                timeline = {}
                hist_text = row.get('hist_text')
                if hist_text:
                    try:
                        timeline = json.loads(hist_text) if isinstance(
                            hist_text, str) else hist_text
                    except Exception:
                        pass

                last_entry = {}
                status_tl = timeline.get('status_timeline', [])
                if status_tl:
                    last_entry = status_tl[-1]

                action_name = row.get('hist_title')
                created_at = row.get('hist_ts')

                rows.append({
                    'id': f"{entity_id}:{created_at}:{row.get('hist_user', '')}",
                    'tenant': row.get('tenant'),
                    'hist_cat': row.get('hist_cat'),
                    'hist_key': row.get('hist_key'),
                    'hist_ts': created_at,
                    'hist_user': row.get('hist_user'),
                    'hist_title': action_name,
                    'hist_text': hist_text,
                    'crt_by_user': row.get('crt_by_user'),
                    'upd_by_user': row.get('upd_by_user'),
                    'crt_by_ts': row.get('crt_by_ts'),
                    'upd_by_ts': row.get('upd_by_ts'),
                    'action': action_name,
                    'user_code': row.get('hist_user'),
                    'created_by': last_entry.get('created_by_display_name', row.get('hist_user')),
                    'old_value': last_entry.get('old_value'),
                    'new_value': last_entry.get('new_value'),
                    'created_at': created_at,
                    'action_details': last_entry.get('details')
                })

            return rows

        except Exception as exc:
            log.error(f"Error retrieving audit actions: {exc}", exc_info=True)
            return []


# ---------------------------------------------------------------------------
# DomainTimelineService – domain-specific subclass of TimelineService
#
# Extend this class (or use it directly) for any domain that needs its own
# set of action constants, status constants, and hist_cat routing rules.
# The DMS domain uses it as-is; other domains can subclass and override
# the _CREATE_ACTIONS / _ADD_ACTIONS / _DELETE_ACTIONS sets and the
# _normalize_status method to fit their own vocabulary.
# ---------------------------------------------------------------------------

class DomainTimelineService:
    """Domain-specific façade over TimelineService.

        Provides:
            - Named action constants  (action_*)  for consistent hist_title values.
            - Named status constants  (status_*)  for consistent status strings.
      - Automatic hist_cat derivation via configurable action-set membership.
      - A log_action() wrapper that normalises statuses before delegating
        to TimelineService.log_action().

    Usage::

        from bps.common.history_timeline import (
            DomainTimelineService,
            log_history_create, log_history_modify,
        )

        log_history_create(
            entity_id=record_id,
            org_cd=tenant,
            user_code=user_code,
            action=DomainTimelineService.action_upload,
            created_by_display='Jane Doe',
            status_after=DomainTimelineService.status_draft,
            action_details={'filename': 'report.pdf'},
        )
    """

    HISTORY_TABLE = TimelineService.HISTORY_TABLE

    HIST_CAT_CREATE = TimelineService.HIST_CAT_CREATE
    HIST_CAT_MODIFY = TimelineService.HIST_CAT_MODIFY
    HIST_CAT_ADD = TimelineService.HIST_CAT_ADD
    HIST_CAT_DELETE = TimelineService.HIST_CAT_DELETE

    # All constants/mappings are externalized via project config file:
    #   config/timeline-domain-constants.json

    _ACTION_CONSTANTS: Dict[str, str] = {}
    _STATUS_CONSTANTS: Dict[str, str] = {}
    _STATUS_ALIASES: Dict[str, str] = {}
    _configured = False

    # Defaults are computed from configured action constants.
    _CREATE_ACTIONS = set()
    _ADD_ACTIONS = set()
    _DELETE_ACTIONS = set()

    _PROJECT_CONFIG_PATH = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        'config',
        'timeline-domain-constants.json',
    )

    @classmethod
    def _resolve_status_value(cls, configured_value: Any) -> str:
        """Resolve status alias target to a concrete status string."""
        if configured_value is None:
            return ''
        value = str(configured_value).strip()
        if not value:
            return ''
        return cls._STATUS_CONSTANTS.get(value.lower(), value)

    @classmethod
    def _load_env_config(cls) -> Dict[str, Any]:
        """Read domain configuration from project config file only."""
        try:
            with open(cls._PROJECT_CONFIG_PATH, 'r', encoding='utf-8') as file:
                parsed = json.load(file)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    @classmethod
    def _ensure_configured(cls) -> None:
        """Ensure external domain configuration has been loaded."""
        if cls._configured:
            return
        cls.configure()
        if not cls._configured:
            raise RuntimeError(
                'Timeline domain config is required. Add project config at '
                'config/timeline-domain-constants.json or call configure_domain_timeline(...) '
                'before using DomainTimelineService constants/methods.'
            )

    @classmethod
    def configure(cls, domain_config: Optional[Dict[str, Any]] = None) -> None:
        """Configure action/status constants and hist_cat routing externally.

        Supported keys in domain_config:
            actions: dict of class constant name -> action string
            statuses: dict of class constant name -> status string
            hist_categories: dict with create|modify|add|delete labels
            create_actions: list[str] mapped to hist_cat='Create'
            add_actions: list[str] mapped to hist_cat='Add'
            delete_actions: list[str] mapped to hist_cat='Delete'
            status_aliases: dict input_status -> status output (or STATUS_* key)
            provider: string label used in timeline response payload
        """
        config = cls._load_env_config()
        if isinstance(domain_config, dict):
            config.update(domain_config)

        actions = config.get('actions') or {}
        statuses = config.get('statuses') or {}

        if not isinstance(actions, dict):
            actions = {}
        if not isinstance(statuses, dict):
            statuses = {}

        cls._ACTION_CONSTANTS = {
            str(k).strip().lower(): str(v)
            for k, v in actions.items()
            if k is not None and v is not None
        }
        cls._STATUS_CONSTANTS = {
            str(k).strip().lower(): str(v)
            for k, v in statuses.items()
            if k is not None and v is not None
        }

        for key, value in cls._ACTION_CONSTANTS.items():
            setattr(cls, key, value)
        for key, value in cls._STATUS_CONSTANTS.items():
            setattr(cls, key, value)

        create_actions = config.get('create_actions')
        add_actions = config.get('add_actions')
        delete_actions = config.get('delete_actions')

        cls._CREATE_ACTIONS = {
            str(v) for v in (
                create_actions if isinstance(create_actions, list) else []
            ) if v
        }
        cls._ADD_ACTIONS = {
            str(v) for v in (
                add_actions if isinstance(add_actions, list) else []
            ) if v
        }
        cls._DELETE_ACTIONS = {
            str(v) for v in (
                delete_actions if isinstance(delete_actions, list) else []
            ) if v
        }

        status_aliases = {}
        custom_status_aliases = config.get('status_aliases') or {}
        if isinstance(custom_status_aliases, dict):
            for raw_key, mapped_status in custom_status_aliases.items():
                key = str(raw_key or '').strip().lower()
                if key:
                    status_aliases[key] = cls._resolve_status_value(
                        mapped_status)
        cls._STATUS_ALIASES = {
            key: value for key, value in status_aliases.items() if value
        }

        provider = config.get('provider')
        TimelineService.configure_provider(provider)

        hist_categories = config.get('hist_categories')
        TimelineService.configure_hist_categories(hist_categories)
        cls.HIST_CAT_CREATE = TimelineService.HIST_CAT_CREATE
        cls.HIST_CAT_MODIFY = TimelineService.HIST_CAT_MODIFY
        cls.HIST_CAT_ADD = TimelineService.HIST_CAT_ADD
        cls.HIST_CAT_DELETE = TimelineService.HIST_CAT_DELETE

        cls._configured = bool(
            cls._ACTION_CONSTANTS or cls._STATUS_CONSTANTS or cls._STATUS_ALIASES
            or cls._CREATE_ACTIONS or cls._ADD_ACTIONS or cls._DELETE_ACTIONS
            or TimelineService.get_provider()
        )

        cls._configured = cls._configured and bool(
            TimelineService.HIST_CAT_CREATE and
            TimelineService.HIST_CAT_MODIFY and
            TimelineService.HIST_CAT_ADD and
            TimelineService.HIST_CAT_DELETE
        )

    @staticmethod
    def _normalize_status(db_status: str) -> str:
        """Map a raw status string to the canonical STATUS_* constant.

        Override in a subclass to support a different status vocabulary.
        """
        DomainTimelineService._ensure_configured()
        if not db_status:
            return DomainTimelineService._STATUS_CONSTANTS.get('status_draft', '')
        return DomainTimelineService._STATUS_ALIASES.get(
            db_status.lower(), db_status.upper())

    @staticmethod
    def _get_hist_cat(action: str) -> str:
        DomainTimelineService._ensure_configured()
        return TimelineService._derive_hist_cat(
            action,
            DomainTimelineService._CREATE_ACTIONS,
            DomainTimelineService._ADD_ACTIONS,
            DomainTimelineService._DELETE_ACTIONS
        )

    @staticmethod
    def _get_current_timestamp() -> int:
        return TimelineService._get_current_timestamp()

    @staticmethod
    def _get_request_guid(entity_id: Any, action: str) -> str:
        return TimelineService._get_request_guid(str(entity_id), action)

    @staticmethod
    def get_or_create_timeline(
        entity_id: Any,
        org_cd: str,
        entity_data: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Return the latest timeline for entity_id, or create a blank one."""
        DomainTimelineService._ensure_configured()
        timeline = TimelineService.get_or_create_timeline(
            str(entity_id), org_cd, entity_data)
        timeline.setdefault('entity_id', str(entity_id))
        timeline.setdefault('provider', TimelineService.get_provider())
        return timeline

    @staticmethod
    def log_action(
        entity_id: Any,
        org_cd: str,
        user_code: str,
        action: str,
        status_before: Optional[str] = None,
        status_after: Optional[str] = None,
        created_by_display: str = 'System',
        action_details: Optional[Dict[str, Any]] = None,
        entity_data: Optional[Dict[str, Any]] = None,
        hist_cat: Optional[str] = None
    ) -> Dict[str, Any]:
        """Normalise statuses and delegate to TimelineService.log_action()."""
        resolved_hist_cat = str(hist_cat).strip(
        ) if hist_cat is not None else ''
        if not resolved_hist_cat:
            resolved_hist_cat = DomainTimelineService._get_hist_cat(action)
        status_before_norm = DomainTimelineService._normalize_status(
            status_before) if status_before else None
        status_after_norm = DomainTimelineService._normalize_status(
            status_after) if status_after else None

        return TimelineService.log_action(
            entity_id=str(entity_id),
            org_cd=org_cd,
            user_code=user_code,
            action=action,
            hist_cat=resolved_hist_cat,
            status_before=status_before_norm,
            status_after=status_after_norm,
            created_by_display=created_by_display,
            action_details=action_details,
            entity_data=entity_data
        )

    @staticmethod
    def get_timeline(entity_id: Any, org_cd: str) -> Dict[str, Any]:
        """Retrieve the latest complete timeline for an entity."""
        return TimelineService.get_timeline(str(entity_id), org_cd)

    @staticmethod
    def get_all_actions(
        entity_id: Any,
        org_cd: str,
        action_filter: Optional[List[str]] = None
    ) -> List[Dict[str, Any]]:
        """Return all history entries for an entity, newest first."""
        return TimelineService.get_all_actions(str(entity_id), org_cd, action_filter)

    # ── Backward-compatible aliases (callers using doc-specific names) ──
    @staticmethod
    def get_document_timeline(entity_id: Any, org_cd: str) -> Dict[str, Any]:
        return DomainTimelineService.get_timeline(entity_id, org_cd)

    @staticmethod
    def get_all_document_actions(
        entity_id: Any,
        org_cd: str,
        action_filter: Optional[List[str]] = None
    ) -> List[Dict[str, Any]]:
        return DomainTimelineService.get_all_actions(entity_id, org_cd, action_filter)


# Initialize constants from external config (if available) at import time.
DomainTimelineService.configure()


def configure_domain_timeline(domain_config: Optional[Dict[str, Any]] = None) -> None:
    """External hook to configure DomainTimelineService from env/file/dict config."""
    DomainTimelineService.configure(domain_config)


# ---------------------------------------------------------------------------
# Generic history logging functions
#
# Four functions — one per hist_cat value.
# Callers pass the entity identifier, action name, and any relevant details.
# Use the action-constant strings from DomainTimelineService (or define your
# own) together with these functions to record any domain event.
#
# Example:
#   from bps.common.history_timeline import (
#       log_history_create, log_history_add,
#       log_history_modify, log_history_delete,
#       DomainTimelineService,
#   )
#
#   log_history_create(
#       entity_id=record_id, org_cd=tenant, user_code=user_code,
#       action=DomainTimelineService.action_upload,
#       created_by_display='Jane Doe',
#       status_after='DRAFT',
#       action_details={'filename': 'report.pdf', 'file_size': 204800},
#   )
# ---------------------------------------------------------------------------

def log_history_create(
    entity_id: Any,
    org_cd: str,
    user_code: str,
    action: str,
    created_by_display: str = 'System',
    status_before: Optional[str] = None,
    status_after: Optional[str] = None,
    action_details: Optional[Dict[str, Any]] = None,
    entity_data: Optional[Dict[str, Any]] = None,
    hist_cat: Optional[str] = None,
) -> Dict[str, Any]:
    """Log a creation event — hist_cat = 'Create'.

    Use for: new entity creation, new version upload, initial record.
    """
    return TimelineService.log_action(
        entity_id=str(entity_id),
        org_cd=org_cd,
        user_code=user_code,
        action=action,
        hist_cat=(str(hist_cat).strip() if hist_cat is not None and str(hist_cat).strip()
                  else TimelineService.HIST_CAT_CREATE),
        status_before=status_before,
        status_after=status_after,
        created_by_display=created_by_display,
        action_details=action_details,
        entity_data=entity_data,
    )


def log_history_add(
    entity_id: Any,
    org_cd: str,
    user_code: str,
    action: str,
    created_by_display: str = 'System',
    status_before: Optional[str] = None,
    status_after: Optional[str] = None,
    action_details: Optional[Dict[str, Any]] = None,
    entity_data: Optional[Dict[str, Any]] = None,
    hist_cat: Optional[str] = None,
) -> Dict[str, Any]:
    """Log an add event — hist_cat = 'Add'.

    Use for: sharing with a user, adding metadata/attributes, linking records.
    """
    return TimelineService.log_action(
        entity_id=str(entity_id),
        org_cd=org_cd,
        user_code=user_code,
        action=action,
        hist_cat=(str(hist_cat).strip() if hist_cat is not None and str(hist_cat).strip()
                  else TimelineService.HIST_CAT_ADD),
        status_before=status_before,
        status_after=status_after,
        created_by_display=created_by_display,
        action_details=action_details,
        entity_data=entity_data,
    )


def log_history_modify(
    entity_id: Any,
    org_cd: str,
    user_code: str,
    action: str,
    created_by_display: str = 'System',
    status_before: Optional[str] = None,
    status_after: Optional[str] = None,
    action_details: Optional[Dict[str, Any]] = None,
    entity_data: Optional[Dict[str, Any]] = None,
    hist_cat: Optional[str] = None,
) -> Dict[str, Any]:
    """Log a modify event — hist_cat = 'Modify'.

    Use for: status changes, approvals, rejections, publishing, access updates.
    """
    return TimelineService.log_action(
        entity_id=str(entity_id),
        org_cd=org_cd,
        user_code=user_code,
        action=action,
        hist_cat=(str(hist_cat).strip() if hist_cat is not None and str(hist_cat).strip()
                  else TimelineService.HIST_CAT_MODIFY),
        status_before=status_before,
        status_after=status_after,
        created_by_display=created_by_display,
        action_details=action_details,
        entity_data=entity_data,
    )


def log_history_delete(
    entity_id: Any,
    org_cd: str,
    user_code: str,
    action: str,
    created_by_display: str = 'System',
    status_before: Optional[str] = None,
    status_after: Optional[str] = None,
    action_details: Optional[Dict[str, Any]] = None,
    entity_data: Optional[Dict[str, Any]] = None,
    hist_cat: Optional[str] = None,
) -> Dict[str, Any]:
    """Log a delete event — hist_cat = 'Delete'.

    Use for: soft-delete, revoking shares, removing metadata/attributes.
    """
    return TimelineService.log_action(
        entity_id=str(entity_id),
        org_cd=org_cd,
        user_code=user_code,
        action=action,
        hist_cat=(str(hist_cat).strip() if hist_cat is not None and str(hist_cat).strip()
                  else TimelineService.HIST_CAT_DELETE),
        status_before=status_before,
        status_after=status_after,
        created_by_display=created_by_display,
        action_details=action_details,
        entity_data=entity_data,
    )
