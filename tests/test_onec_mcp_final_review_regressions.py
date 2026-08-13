from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

import integrations.onec_mcp.adapter as adapter_module
from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools
from integrations.onec_mcp.transport import (
    McpServerSpec,
    McpTransportError,
    NativeReply,
    NativeServer,
    NativeTool,
)
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    OperationControls,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SourcePath,
)


class _FakeTransport:
    def __init__(self) -> None:
        self.tools: dict[NativeServer, frozenset[NativeTool]] = {
            NativeServer.FILES: frozenset({NativeTool.FILES_SEARCH, NativeTool.FILES_READ}),
            NativeServer.DUMP: frozenset({NativeTool.DUMP_OBJECTS}),
            NativeServer.LOAD: frozenset({NativeTool.LOAD_OBJECTS}),
        }
        self.replies: dict[NativeTool, NativeReply] = {}
        self.calls: list[NativeTool] = []
        self.probe_controls: list[OperationControls] = []

    async def list_tools(
        self,
        server: McpServerSpec,
        controls: OperationControls,
    ) -> frozenset[NativeTool]:
        self.probe_controls.append(controls)
        return self.tools.get(server.server, frozenset())

    async def call(
        self,
        server: McpServerSpec,
        tool: NativeTool,
        arguments: Mapping[str, object],
        controls: OperationControls,
    ) -> NativeReply:
        del server, arguments, controls
        self.calls.append(tool)
        return self.replies[tool]

    async def close(self) -> None:
        return None


def _settings(tmp_path: Path) -> OneCMcpSettings:
    upstream = tmp_path / "vendor" / "1C_mcp"
    for relative in (
        "packages/mcp-1c-files/server.py",
        "packages/mcp-1c-dump/server.py",
        "packages/mcp-1c-load/server.py",
        "packages/shared/onec_mcp_shared/__init__.py",
    ):
        path = upstream / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# fixture\n", encoding="utf-8")
    (upstream / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (upstream / ".onec-mcp-revision").write_text(
        "a838104bd9ed0083892fc5519d09662b821edeff\n",
        encoding="utf-8",
    )
    source = tmp_path / "source"
    workspace = tmp_path / "workspace"
    source.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"fixture")
    infobase = tmp_path / "test-infobase"
    infobase.mkdiŠˆ™]\›ˆÛ™PÓXÜÙ][™ÜÊˆ\Ý™X[WÜ›ÛÝ]\Ý™X[Kˆ]Û—Ù^XÝ]X›OT]
Þ\Ë™^XÝ]X›JKœ™\ÛÛ™J
KˆÛÝ\˜ÙWÜ›ÛÝ\ÛÝ\˜ÙKˆÛÜšÜÜXÙWÜ›ÛÝ]ÛÜšÜÜXÙKˆ]šY[˜ÙWÜ›ÛÝ]\Ü]È™]šY[˜ÙH‹ˆÛ™X×Ù^XÝ]X›OY^XÝ]X›Kˆ\ÜÜØX›WÝ\ÝÚ[™›Ø˜\ÙOZ[™›Ø˜\ÙKˆ
B‚‚™YˆÜØÛÜJØš™XÝÝ\NˆÝˆHØ][ÙÈ‹˜[YNˆÝˆH’][\ÈŠHOˆÜ\˜][Û”ØÛÜN‚ˆ\™Ù]HÛÛ™šYÝ\˜][Û•\™Ù]
Øš™XÝÝ\K˜[YJBˆ™]\›ˆÜ\˜][Û”ØÛÜKœ\X[

™\ÛÝ\˜ÙT™Y‹™œ›ÛWÝ\™Ù]
\™Ù]
K
JB‚‚™YˆÝÜš]WØØ][Ù×ÜÛÝ\˜ÙJÙ][™ÜÎˆÛ™PÓXÜÙ][™ÜË™[]]™NˆÝˆHØ][ÙÜËÒ][\Ëž[ŠHOˆ›Û™N‚ˆ]HÙ][™ÜËÛÜšÜÜXÙWÜ›ÛÝÈ™[]]™Bˆ]œ\™[›ZÙ\Š\™[ÏUYK^\ÝÛÚÏUYJBˆ]Üš]WÝ^
[Ïˆ‹[˜ÛÙ[™ÏH]‹NŠB‚‚]\Ý›X\šË˜\Þ[˜Ú[Â˜\Þ[˜ÈYˆ\ÝÛÛ™×Û]™YØY\\—Ü™]˜[Y]\×Û]]][Û—Ü]×Ø™Y›Ü™WÙ\Ü]Ú
ˆ\Ü]ˆ]ŠHOˆ›Û™N‚ˆÙ][™ÜÈHÜÙ][™ÜÊ\Ü]
BˆÝÜš]WØØ][Ù×ÜÛÝ\˜ÙJÙ][™ÜÊBˆ˜ZÙHHÑ˜ZÙU˜[œÜÜ

BˆY\\ˆHÛ™PÓXÜÛÛÊÙ][™ÜË˜[œÜÜY˜ZÙJBˆ\ÜÙ\Y\\‹˜Ø\Xš[]Y\Ê
Kœ™\]Z\™JØ\Xš[]S˜[YK“ÐQÐÒS‘ÑTÊK˜]˜Z[X›B‚ˆ\ÜÙ\Ù][™ÜË™\ÜÜØX›WÝ\ÝÚ[™›Ø˜\ÙH\È›Ý›Û™BˆÜšYÚ[˜[HÙ][™ÜË™\ÜÜØX›WÝ\ÝÚ[™›Ø˜\ÙBˆÜšYÚ[˜[œ›Y\Š
BˆÝ]ÚYHH\Ü]È›Ý]ÚYKZ[™›Ø˜\ÙH‚ˆÝ]ÚYK›ZÙb€¢G'“ ¢÷&–v–æÂç7–ÖÆ–æµ÷Fò†÷WG6–FRÂF&vWEö—5öF—&V7F÷'“ÕG'VR¢W†6WB„æ÷D–×ÆVÖVçFVDW'&÷"Âõ4W'&÷"“ ¢—FW7Bç6¶—‚'7–ÖÆ–æ²7&VF–öâ—2Væf–Æ&ÆRöâF†—2'VææW"" ¢v—F‚—FW7Bç&—6W2„Ö7G&ç7÷'DW'&÷"“ ¢FFW"å÷6W'fW%÷7V2„æF—fU6W'fW"äÄôB¢&W7VÇBÒv—BFFW"æÆöEö6†ævW2‚…6÷W&6UF‚‚$6FÆöw2ô—FV×2ç†ÖÂ"’Â’Â÷66÷R‚’ ¢76W'B&W7VÇBç7FGW2—2÷W&F–öå7FGW2åTäd”Ä$ÄP¢76W'Bf¶Ræ6ÆÇ2ÓÒµÐ  ¤—FW7BæÖ&²æ7–æ6–ð¦7–æ2FVbFW7EöÆöE÷F…÷&WV—&W5öW†7E÷–ææVEöö&¦V7EöF—&V7F÷'’‡F×÷Fƒ¢F‚’ÓâæöæS ¢6WGF–æw2Ò÷6WGF–æw2‡F×÷F‚¢÷w&—FUö6FÆöu÷6÷W&6R‡6WGF–æw2Â$6FÆöt&6·Wô—FV×2ç†ÖÂ"¢f¶RÒôf¶UG&ç7÷'B‚¢FFW"ÒöæT4Ö7FööÇ2‡G6WGF–æw2ÂG&ç7÷'CÖf¶R ¢&W7VÇBÒv—BFFW"æÆöEö6†ævW2‚…6÷W&6UF‚‚$6FÆöt&6·Wô—FV×2ç†ÖÂ"’Â’Â÷66÷R‚’ ¢76W'B&W7VÇBç7FGW2—2÷W&F–öå7FGW2äd”ÄT@¢76W'B&W7VÇBæf–ÇW&R—2æ÷BæöæRæB&W7VÇBæf–ÇW&Ræ¶–æB—2f–ÇW&T¶–æBä”ådÄ”Eô”åU@¢76W'Bf¶Ræ6ÆÇ2ÓÒµÐ  ¤—FW7BæÖ&²æ7–æ6–ð¦7–æ2FVbFW7EöGV×÷7V66W75÷&WV—&W5öW†—7F–æu÷&VÅ÷v÷&·76Uöf–ÆW2‡F×÷Fƒ¢F‚’ÓâæöæS ¢6WGF–æw2Ò÷6WGF–æw2‡F×÷F‚¢f¶RÒôf¶UG&ç7÷'B‚¢f¶Rç&WÆ–W5´æF—fUFööÂäETÕôô$¤T5E5ÒÒæF—fU&WÇ’€¢²&ö²#¢G'VRÂ&GV×VEF‡2#¢²$6FÆöw2ô—FV×2ç†ÖÂ%×ÒÀ¢ãÀ¢¢FFW"ÒöæT4Ö7FööÇ2‡6WGF–æw2ÂG&ç7÷'CÖf¶R¢F&vWBÒ6öæf–wW&F–öåF&vWB‚$6FÆör"Â$—FV×2" ¢&W7VÇBÒv—BFFW"æGV×öö&¦V7G2‚‡F&vWBÂ’Â÷66÷R‚’ ¢76W'B&W7VÇBç7FGW2—2÷W&F–öå7FGW2åTä´äõtà¢76W'B&W7VÇBæf–ÇW&R—2æ÷BæöæRæB&W7VÇBæf–ÇW&Ræ¶–æB—2f–ÇW&T¶–æBåTä´äõtåõ5DDP¢76W'Bæ÷B&W7VÇBç7V66VVFV@  ¤—FW7BæÖ&²æ7–æ6–ð¦7–æ2FVbFW7EöÆöE÷7V66W75÷v—F…öæöç¦W&õöW†—Eö6öFU÷&WV—&W5÷&V6öæ6–Æ–F–öâ‡F×÷Fƒ¢F‚’ÓâæöæS ¢6WGF–æw2Ò÷6WGF–æw2‡F×÷F‚¢÷w&—FUö6FÆöu÷6÷W&6R‡6WGF–æw2¢f¶RÒôf¶UG&ç7÷'B‚¢f¶Rç&WÆ–W5´æF—fUFööÂäÄôEôô$¤T5E5ÒÒæF—fU&WÇ’€¢²&ö²#¢G'VRÂ&W†—D6öFR#¢Â'7F÷&vTöffÆ–æR#¢fÇ6WÒÀ¢ãÀ¢¢FFW"ÒöæT4Ö7FööÇ2‡6WGF–æw2ÂG&ç7÷'CÖf¶R ¢&W7VÇBÒv—BFFW"æÆöEö6†ævW2‚…6÷W&6UF‚‚$6FÆöw2ô—FV×2ç†ÖÂ"’Â’Â÷66÷R‚’ ¢76W'B&W7VÇBç7FGW2—2÷W&F–öå7FGW2åTä´äõtà¢76W'B&W7VÇBæf–ÇW&R—2æ÷BæöæRæB&W7VÇBæf–ÇW&Ræ¶–æB—2f–ÇW&T¶–æBåTä´äõtåõ5DDP¢76W'B&W7VÇBæf–ÇW&Rç&WG'–&–Æ—G’—2&WG'–&–Æ—G’äeDU%õ$T4ôä4”Ä”D”ôà  ¤—FW7BæÖ&²æ7–æ6–ð¦7–æ2FVbFW7EöFWFW&Ö–æ—7F–5÷&÷Fö6öÅöf–ÇW&Uö—5öæ÷E÷6fU÷Fõ÷&WG'’‡F×÷Fƒ¢F‚’ÓâæöæS ¢f¶RÒôf¶UG&ç7÷'B‚¢f¶Rç&WÆ–W5´æF—fUFööÂäd”ÄU5õ4T$4…ÒÒæF—fU&WÇ’€¢²&ö²#¢G'VRÂ&†—G2#¢·²'&VÂ#¢"ââö÷WG6–FRæ'6Â"Â&Æ–æR#¢Â'FW‡B#¢&&B'Õ×ÒÀ¢ãÀ¢¢FFW"ÒöæT4Ö7FööÇ2…÷6WGF–æw2‡F×÷F‚’ÂG&ç7÷'CÖf¶R ¢&W7VÇBÒv—BFFW"ç6V&6…ö6öFR‚&&B" ¢76W'B&W7VÇBç7FGW2—2÷W&F–öå7FGW2äd”ÄT@¢76W'B&W7VÇBæf–ÇW&R—2æ÷BæöæRæB&W7VÇBæf–ÇW&Ræ¶–æB—2f–ÇW&T¶–æBä”åDU$äÀ¢76W'B&W7VÇBæf–ÇW&Rç&WG'–&–Æ—G’—2&WG'–&–Æ—G’ääUdU   ¤—FW7BæÖ&²æ7–æ6–ð¦7–æ2FVbFW7E÷&ö&U÷W6W5öFFW%öÖ–æuö5÷6–ævÆU÷6÷W&6Uööe÷G'WF‚€¢F×÷Fƒ¢F‚À¢Ööæ¶W—F6ƒ¢—FW7BäÖöæ¶W•F6‚À¢’ÓâæöæS ¢f¶RÒôf¶UG&ç7÷'B‚¢f¶RçFööÇ5´æF—fU6W'fW"äd”ÄU5ÒÒg&÷¦Vç6WB‡´æF—fUFööÂäd”ÄU5õ$TGÒ¢÷&–v–æÂÒFFW%öÖöGVÆRåöæF—fUöf÷%ö6&–Æ—G ¢FVb&VÖVB†6&–Æ—G“¢6&–Æ—G”æÖR’ÓâGWÆU´æF—fU6W'fW"ÂæF—fUFööÅÒÂæöæS ¢–b6&–Æ—G’—26&–Æ—G”æÖRå4T$4…ô4ôDS ¢&WGW&âæF—fU6W'fW"äd”ÄU2ÂæF—fUFööÂäd”ÄU5õ$T@¢&WGW&â÷&–v–æÂ†6&–Æ—G’ ¢Ööæ¶W—F6‚ç6WFGG"†FFW%öÖöGVÆRÂ%öæF—fUöf÷%ö6&–Æ—G’"Â&VÖVB¢FFW"ÒöæT4Ö7FööÇ2…÷6WGF–æw2‡F×÷F‚’ÂG&ç7÷'CÖf¶R ¢Öæ–fW7BÒv—BFFW"ç&ö&Uö6&–Æ—F–W2‚ ¢76W'BÖæ–fW7Bç&WV—&R„6&–Æ—G”æÖRå4T$4…ô4ôDR’æf–Æ&ÆP  ¤—FW7BæÖ&²æ7–æ6–ð¦7–æ2FVbFW7E÷&ö&U÷6W'fW'5÷6†&UööæUö'6öÇWFU÷F–ÖV÷WEö'VFvWB‡F×÷Fƒ¢F‚’ÓâæöæS ¢f¶RÒôf¶UG&ç7÷'B‚¢FFW"ÒöæT4Ö7FööÇ2…÷6WGF–æw2‡F×÷F‚’ÂG&ç7÷'CÖf¶R ¢v—BFFW"ç&ö&Uö6&–Æ—F–W2„÷W&F–öä6öçG&öÇ2‡F–ÖV÷WE÷6V6öæG3ÓR’ ¢76W'BÆVâ†f¶Rç&ö&Uö6öçG&öÇ2’ÓÒ0¢FVFÆ–æW2Ò¶—FVÒæFVFÆ–æRf÷"—FVÒ–âf¶Rç&ö&Uö6öçG&öÇ7Ð¢76W'BÆVâ†FVFÆ–æW2’ÓÒ¢76W'BæöæRæ÷B–âFVFÆ–æW0¢76W'BÆÂ†—FVÒçF–ÖV÷WE÷6V6öæG2—2æöæRf÷"—FVÒ–âf¶Rç&ö&Uö6öçG&öÇ2 