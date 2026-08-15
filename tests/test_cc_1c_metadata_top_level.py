from __future__ import annotations

from integrations.cc_1c_skills.metadata import _inspect_source, _verify_requested_attribute
from tools.metadata import AddAttributeRequest, MetadataAttributeDefinition, MetadataAttributeType
from tools.onec import ConfigurationTarget

REQUEST = AddAttributeRequest(
    ConfigurationTarget("Catalog", "Items"),
    MetadataAttributeDefinition("NewField", MetadataAttributeType.string(50)),
)


def test_nested_tabular_attribute_is_not_a_top_level_duplicate() -> None:
    source = b"""<Catalog>
<Properties><Name>Items</Name></Properties>
<ChildObjects>
  <TabularSection>
    <Properties><Name>Rows</Name></Properties>
    <ChildObjects>
      <Attribute><Properties><Name>NewField</Name></Properties></Attribute>
    </ChildObjects>
  </TabularSection>
</ChildObjects>
</Catalog>"""

    assert _inspect_source(source, REQUEST) is None


def test_semantic_attestation_requires_requested_top_level_attribute() -> None:
    nested_only = b"""<Catalog>
<Properties><Name>Items</Name></Properties>
<ChildObjects>
  <TabularSection>
    <Properties><Name>Rows</Name></Properties>
    <ChildObjects>
      <Attribute><Properties><Name>NewField</Name></Properties></Attribute>
    </ChildObjects>
  </TabularSection>
</ChildObjects>
</Catalog>"""
    assert _verify_requested_attribute(nested_only, REQUEST) is not None

    top_level = b"""<Catalog>
<Properties><Name>Items</Name></Properties>
<ChildObjects>
  <Attribute>
    <Properties>
      <Name>NewField</Name>
      <Type><Type>xs:string</Type><StringQualifiers><Length>50</Length></StringQualifiers></Type>
    </Properties>
  </Attribute>
</ChildObjects>
</Catalog>"""
    assert _verify_requested_attribute(top_level, REQUEST) is None
