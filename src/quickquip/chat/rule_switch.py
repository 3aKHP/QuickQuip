from collections import OrderedDict
import os
from pathlib import Path

from filelock import FileLock

from quickquip.chat.config import CHAIN_GAME_CONFIGS, CONTEXT_REPLY_RULES, TEXT_REPLY_RULES
from quickquip.common.config_writes import configuration_write
from quickquip.common.persistence import load_json, save_json
from quickquip.configuration.paths import data_directory


# 系统/模块规则与历史保留的规则名（保留是为了兼容已有 rule_switch.json）。
# TOML 加载出来的规则名会在模块加载时自动并入 SWITCHABLE_RULES。
_BUILTIN_SWITCHABLE_RULES: set[str] = {
    # 模块级
    "daily_briefing",
    "daily_summary",
    "repeat_follow_read",
    "repeat_trim_last",
    "repeat_same_user_warning",
    "good_girl_chain_start",
    "good_girl_chain_progress",
    "timezone_wake",
    "timezone_sleep",
    "sts_card_le",
    "llm_chat",
    "llm_quote_reply",
    "llm_at_mention",
    "scheduled_message_llm",
    "tieba_random_post",
    "emoji_pin",
    "awakening_extend",
    "awakening_interest",
    "awakening_fallback",
    "awakening_boredom",
    "awakening_relevance",
    "awakening_qa",
}


def _collect_config_rule_names() -> set[str]:
    names: set[str] = set()
    for rule in TEXT_REPLY_RULES:
        name = rule.get("name")
        if name:
            names.add(name)
    for rule in CONTEXT_REPLY_RULES:
        name = rule.get("name")
        if name:
            names.add(name)
    for game in CHAIN_GAME_CONFIGS:
        name = game.get("name")
        if name:
            names.add(f"{name}_start")
            names.add(f"{name}_progress")
    return names


SWITCHABLE_RULES: set[str] = set()


def rebuild_switchable_rules() -> None:
    """Repopulate SWITCHABLE_RULES in place from builtin + current TOML-derived rule names."""
    SWITCHABLE_RULES.clear()
    SWITCHABLE_RULES.update(_BUILTIN_SWITCHABLE_RULES)
    SWITCHABLE_RULES.update(_collect_config_rule_names())


rebuild_switchable_rules()


class GroupRuleSwitch:
    def __init__(self, max_groups: int = 1024):
        self.max_groups = max_groups
        self.disabled: OrderedDict[str, set[str]] = OrderedDict()
        self._saved = None
        self._stat_sig: tuple[int, int, int] | None = None

    @staticmethod
    def _stat_signature(path: Path) -> tuple[int, int, int] | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    @staticmethod
    def _resolve_data_dir(target: Path, data_dir: Path | None) -> Path:
        if data_dir is not None:
            return Path(data_dir)
        return data_directory(target.resolve())

    def _touch(self, group_key: str) -> None:
        if group_key in self.disabled:
            self.disabled.move_to_end(group_key)

    def _prune(self) -> None:
        while len(self.disabled) > self.max_groups:
            self.disabled.popitem(last=False)

    def disable(self, group_id: int | str, rule_name: str) -> bool:
        if rule_name not in SWITCHABLE_RULES:
            return False
        group_key = str(group_id)
        if group_key not in self.disabled:
            self.disabled[group_key] = set()
        self._touch(group_key)
        self._prune()
        self.disabled[group_key].add(rule_name)
        return True

    def enable(self, group_id: int | str, rule_name: str) -> bool:
        if rule_name not in SWITCHABLE_RULES:
            return False
        group_key = str(group_id)
        disabled_set = self.disabled.get(group_key)
        if disabled_set is None:
            return True
        disabled_set.discard(rule_name)
        if not disabled_set:
            self.disabled.pop(group_key, None)
        return True

    def is_enabled(self, group_id: int | str, rule_name: str) -> bool:
        disabled_set = self.disabled.get(str(group_id))
        if disabled_set is None:
            return True
        return rule_name not in disabled_set

    def list_disabled(self, group_id: int | str) -> set[str]:
        return set(self.disabled.get(str(group_id), set()))

    def format_rules(self, group_id: int | str) -> str:
        disabled_set = self.list_disabled(group_id)
        lines = ["规则列表："]
        for rule in sorted(SWITCHABLE_RULES):
            status = "OFF" if rule in disabled_set else "ON"
            lines.append(f"  [{status}] {rule}")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {gid: sorted(rules) for gid, rules in self.disabled.items()}

    def _build_disabled(self, data: dict) -> OrderedDict[str, set[str]]:
        next_disabled: OrderedDict[str, set[str]] = OrderedDict()
        for gid, rules in data.items():
            if not isinstance(rules, (list, tuple, set)):
                continue
            valid = set(rules) & SWITCHABLE_RULES
            if valid:
                next_disabled[str(gid)] = valid
        while len(next_disabled) > self.max_groups:
            next_disabled.popitem(last=False)
        return next_disabled

    def from_dict(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        self.disabled = self._build_disabled(data)

    def set_enabled_locked(
        self,
        path: str | Path,
        group_id: int | str,
        rule_name: str,
        enabled: bool,
        *,
        data_dir: Path | None = None,
    ) -> bool:
        """Atomically apply a single-rule toggle under write.lock -> file.lock.

        Reads the current disk state into a fresh candidate dict, applies only
        this rule's delta (preserving unrelated/legacy entries), writes durably,
        and atomically swaps ``self.disabled``. Returns the previous enabled state.
        """
        if rule_name not in SWITCHABLE_RULES:
            raise ValueError(f"Unknown rule: {rule_name}")
        target = Path(path)
        group_key = str(group_id)
        resolved_data_dir = self._resolve_data_dir(target, data_dir)
        with configuration_write(resolved_data_dir), FileLock(str(target) + ".lock"):
            disk = load_json(target)
            raw_disk: dict[str, list[str]] = {}
            if isinstance(disk, dict):
                for gid, rules in disk.items():
                    if isinstance(rules, (list, tuple, set)):
                        raw_disk[str(gid)] = [str(r) for r in rules]
            elif target.exists():
                # Existing file is corrupt JSON; fall back to current in-memory state.
                raw_disk = self.to_dict()

            current_rules = set(raw_disk.get(group_key, ()))
            old_enabled = rule_name not in current_rules
            if enabled:
                current_rules.discard(rule_name)
                if current_rules:
                    raw_disk[group_key] = sorted(current_rules)
                else:
                    raw_disk.pop(group_key, None)
            else:
                current_rules.add(rule_name)
                raw_disk[group_key] = sorted(current_rules)

            # Prune only in-memory LRU representation while preserving unknown legacy rules on disk.
            next_disabled = self._build_disabled(raw_disk)
            save_json(target, raw_disk)
            self.disabled = next_disabled
            self._saved = self.to_dict()
            self._stat_sig = self._stat_signature(target)
        return old_enabled

    def save(self, path: str | Path, *, data_dir: Path | None = None) -> None:
        target = Path(path)
        value = self.to_dict()
        if self._saved == value:
            return
        resolved_data_dir = self._resolve_data_dir(target, data_dir)
        with configuration_write(resolved_data_dir), FileLock(str(target) + ".lock"):
            previous = load_json(target)
            if previous == value or (previous is None and not value and not target.exists()):
                self._saved = value
                self._stat_sig = self._stat_signature(target)
                return
            save_json(target, value)
            self._saved = value
            self._stat_sig = self._stat_signature(target)

    def load(self, path: str | Path) -> None:
        target = Path(path)
        sig = self._stat_signature(target)
        data = load_json(target)
        if isinstance(data, dict):
            self.from_dict(data)
            self._stat_sig = sig
        elif not target.exists():
            self._stat_sig = None
        self._saved = self.to_dict()

    def reload_if_changed(self, path: str | Path) -> bool:
        """Reload *path* only when ``(st_ino, st_mtime_ns, st_size)`` changed."""
        target = Path(path)
        sig = self._stat_signature(target)
        if sig is None:
            if not target.exists() and self._stat_sig is not None:
                self._stat_sig = None
                self.disabled = OrderedDict()
                self._saved = {}
                return True
            return False
        if sig == self._stat_sig:
            return False
        data = load_json(target)
        if not isinstance(data, dict):
            return False
        self.from_dict(data)
        self._saved = self.to_dict()
        self._stat_sig = sig
        return True
