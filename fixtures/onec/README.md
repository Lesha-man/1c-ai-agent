# 1C integration fixture

`TestConfiguration/` is the repository-controlled source of truth for the first real 1C integration fixture. CI never relies on a manually maintained `.1CD` database.

## Current fixture

The fixture intentionally stays small and deterministic. It contains a Russian language, two common modules, and one tiny subsystem. The authoritative mutation target is `CommonModule.М`:

```bsl
Функция ЗначениеФикстуры() Экспорт
	Возврат "baseline";
КонецФункции
```

The real integration harness edits only a run-specific dumped copy of that module from `"baseline"` to `"changed"`; the checked-in fixture remains untouched.

The XML scaffold is derived from the tested `cc-1c-skills` fixture `tests/skills/cases/subsystem-edit/fixtures/lf-subsystem` at commit `fddaca37e7ca1054be980e7438f2f71330540fd3`. The target common module is made server-available so the real `/CheckConfig -Server` gate compiles its BSL. See `THIRD_PARTY_LICENSES.md` for provenance/license information.

## Lifecycle

1. create a fresh run-specific file infobase;
2. full-load this checked-in configuration source;
3. update the database configuration for initial materialization;
4. partially dump `CommonModule.М`;
5. verify the baseline marker and hash;
6. edit only the dumped BSL copy;
7. partially load that one BSL file;
8. run a real Designer logical-integrity/server-module check;
9. partially re-dump the module and verify the changed state independently;
10. destroy the complete run-specific infobase/work directory in `finally`.

No integration test may depend on state left by a previous run. Never use this fixture as a customer/development infobase or commit a generated `1Cv8.1CD` as fixture truth.
