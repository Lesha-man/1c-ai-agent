from agent.discovery.resolution import dependency_identifiers, resolve_source_resource
from tools.onec import SourcePath


def test_resolver_uses_stable_child_target_grammar() -> None:
    cases = {
        "Documents/Order/Ext/ObjectModule.bsl": "Document.Order",
        "Documents/Order/Forms/Main/Ext/Form/Module.bsl": "Document.Order.Form.Main",
        "Documents/Order/Commands/Approve.xml": "Document.Order.Command.Approve",
        "Documents/Order/Templates/Print.xml": "Document.Order.Template.Print",
        "CommonModules/Shared/Ext/Module.bsl": "CommonModule.Shared",
    }
    for path, expected in cases.items():
        layer, target = resolve_source_resource(SourcePath(path))
        assert layer == "main"
        assert target is not None and target.reference == expected


def test_dependency_scan_ignores_comments_and_string_literals() -> None:
    content = '''RealChecks.Validate();
// LegacyChecks.Validate();
Сообщить("StringChecks.Validate()");
Text = "escaped "" FakeChecks.Run()";
'''
    assert dependency_identifiers(content) == ("RealChecks",)
