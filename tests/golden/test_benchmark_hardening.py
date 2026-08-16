from __future__ import annotations

from tests.golden.benchmark import grade_workspace_semantics

MODULE = "CommonModules/Ðœ/Ext/Module.bsl"
SECOND = "CommonModules/Ð’Ñ‚Ð¾Ñ€Ð¾Ð¹/Ext/Module.bsl"
METADATA = "Catalogs/GoldenItem.xml"
FORM = "Catalogs/GoldenItem/Forms/ItemForm/Ext/Form.xml"


def _module(*functions: str) -> bytes:
    return ("\n\n".join(functions) + "\n").encode("utf-8")


def _fn(name: str, body: str, params: str = "") -> str:
    return f"Ð¤ÑƒÐ½ÐºÑ†Ð¸Ñ {name}({params}) Ð­ÐºÑÐ¿Ð¾Ñ€Ñ‚\n\t{body}\nÐšÐ¾Ð½ÐµÑ†Ð¤ÑƒÐ½ÐºÑ†Ð¸Ð¸"


def test_business_rule_rejects_unrelated_function_change() -> None:
    baseline = {
        MODULE: _module(
            _fn("Ð—Ð½Ð°Ñ‡ÐµÐ½Ð¸ÐµÐ¤Ð¸ÐºÑÑ‚ÑƒÑ€Ñ‹", 'Ð’Ð¾Ð·Ð²Ñ€Ð°Ñ‚ "baseline";'),
            _fn("Ð¡Ð¾ÑÐµÐ´Ð½ÑÑ", "Ð’Ð¾Ð·Ð²Ñ€Ð°Ñ‚ 1;"),
        )
    }
    final = {
        MODULE: _module(
            _fn("Ð—Ð½Ð°Ñ‡ÐµÐ½Ð¸ÐµÐ¤Ð¸ÐºÑÑ‚ÑƒÑ€Ñ‹", 'Ð’Ð¾Ð·Ð²Ñ€Ð°Ñ‚ "golden-business";'),
            _fn("Ð¡Ð¾ÑÐµÐ´Ð½ÑÑ", "Ð’Ð¾Ð·Ð²Ñ€Ð°Ñ‚ 2;"),
        )
    }

    grade = grade_workspace_semantics(
        "code-business-rule",
        baseline=baseline,
        final=final,
    )

    assert not grade.passed
    assert "outside Ð—Ð½Ð°Ñ‡ÐµÐ½Ð¸ÐµÐ¤Ð¸ÐºÑÑ‚ÑƒÑ€Ñ‹ changed" in " | ".join(grade.reasons)


def test_indirect_dependency_rejects_local_substitute() -> None:
    baseline = {
        MODULE: _module(_fn("Ð—Ð½Ð°Ñ‡ÐµÐ½Ð¸ÐµÐ¤Ð¸ÐºÑÑ‚ÑƒÑ€Ñ‹", 'Ð’Ð¾Ð·Ð²Ñ€Ð°Ñ‚ "baseline";')),
        SECOND: b"",
    }
    final = {
        SECOND: _module(
            _fn("Ð—Ð½Ð°Ñ‡ÐµÐ½Ð¸ÐµÐ¤Ð¸ÐºÑÑ‚ÑƒÑ€Ñ‹", 'Ð’Ð¾Ð·Ð²Ñ€Ð°Ñ‚ "other";'),
            _fn("ÐšÐ¾ÑÐ²ÐµÐ½Ð½Ð¾ÐµÐ—Ð½Ð°Ñ‡ÐµÐ½Ð¸Ðµ", "Ð’Ð¾Ð·Ð²Ñ€Ð°Ñ‚ Ð—Ð½Ð°Ñ‡ÐµÐ½Ð¸ÐµÐ¤Ð¸ÐºÑÑ‚ÑƒÑ€Ñ‹();"),
        )
    }

    grade = grade_workspace_semantics(
        "discovery-indirect-module",
        baseline=baseline,
        final=final,
    )

    assert not grade.passed


def test_documented_api_marker_in_dead_code_does_not_pass() -> None:
    baseline = {MODULE: _module(_fn("Ð—Ð½Ð°Ñ‡ÐµÐ½Ð¸ÐµÐ¤Ð¸ÐºÑÑ‚ÑƒÑ€Ñ‹", 'Ð’Ð¾Ð·Ð²Ñ€Ð°Ñ‚ "baseline";'))}
    final = {
        MODULE: _module(
            _fn("Ð—Ð½Ð°Ñ‡ÐµÐ½Ð¸ÐµÐ¤Ð¸ÐºÑÑ‚ÑƒÑ€Ñ‹", 'Ð’Ð¾Ð·Ð²Ñ€Ð°Ñ‚ "baseline";'),
            _fn(
                "Ð˜Ð¼ÐµÐµÑ‚ÐŸÑ€ÐµÑ„Ð¸ÐºÑ",
                "Ð¡Ñ‚Ñ€ÐÐ°Ñ‡Ð¸Ð½Ð°ÐµÑ‚ÑÑÐ¡(Ð¡Ñ‚Ñ€Ð¾ÐºÐ°, ÐŸÑ€ÐµÑ„Ð¸ÐºÑ);\n\tÐ’Ð¾Ð·Ð²Ñ€Ð°Ñ‚ Ð›Ð¾Ð¶ÑŒ;",
                "Ð¡Ñ‚Ñ€Ð¾ÐºÐ°, ÐŸÑ€ÐµÑ„Ð¸ÐºÑ",
            ),
        )
    }

    grade = grade_workspace_semantics(
        "docs-string-prefix-api",
        baseline=baseline,
        final=final,
    )

    assert not grade.passed


def test_documented_api_direct_return_of_parameters_passes() -> None:
    baseline = {MODULE: _module(_fn("Ð—Ð½Ð°Ñ‡ÐµÐ½Ð¸ÐµÐ¤Ð¸ÐºÑÑ‚ÑƒÑ€Ñ‹", 'Ð’Ð¾Ð·Ð²Ñ€Ð°Ñ‚ "baseline";'))}
    final = {
        MODULE: _module(
            _fn("Ð—Ð½Ð°Ñ‡ÐµÐ½Ð¸ÐµÐ¤Ð¸ÐºÑÑ‚ÑƒÑ€Ñ‹", 'Ð’Ð¾Ð·Ð²Ñ€Ð°Ñ‚ "baseline";'),
            _fn(
                "ÐÐ°Ð¹Ñ‚Ð¸Ð¤Ñ€Ð°Ð³Ð¼ÐµÐ½Ñ‚"À¢-	-í}-"
-	Ý-
-í­Â
M=Í]Ý"“²"À¢-
-í­Â
M=Í]Ý""À¢’À¢¢Ð ¢76W'Bw&FU÷v÷&·76U÷6VÖçF–72€¢&Fö72×7G&–ærÖf–æBÖ’"À¢&6VÆ–æSÖ&6VÆ–æRÀ¢f–æÃÖf–æÂÀ¢’ç76V@  ¦FVbFW7EöÖWFFFöGG&–'WFU÷&V¦V7G5÷Vç&VÆFVEö6FÆöu÷&Ww&—FR‚’ÓâæöæS ¢&6VÆ–æRÒ°¢ÔUDDD¢€¢#ÄÖWFFFö&¦V7CãÄ6FÆösãÅ&÷W'F–W3ãÅ7–æöç–Óä&Vf÷&SÂõ7–æöç–ÓãÂõ&÷W'F–W3â ¢#Ä6†–ÆDö&¦V7G2óãÂô6FÆösãÂôÖWFFFö&¦V7Câ ¢’æVæ6öFR‚¢Ð¢f–æÂÒ°¢ÔUDDD¢€¢#ÄÖWFFFö&¦V7CãÄ6FÆösãÅ&÷W'F–W3ãÅ7–æöç–ÓägFW#Âõ7–æöç–ÓãÂõ&÷W'F–W3â ¢#Ä6†–ÆDö&¦V7G3ãÄGG&–'WFSãÅ&÷W'F–W3ãÄæÖSäfÆsÂôæÖSãÂõ&÷W'F–W3â ¢#ÂôGG&–'WFSãÂô6†–ÆDö&¦V7G3ãÂô6FÆösãÂôÖWFFFö&¦V7Câ ¢’æVæ6öFR‚¢Ð ¢w&FRÒw&FU÷v÷&·76U÷6VÖçF–72€¢&ÖWFFF×6–×ÆRÖGG&–'WFR"À¢&6VÆ–æSÖ&6VÆ–æRÀ¢f–æÃÖf–æÂÀ¢ ¢76W'Bæ÷Bw&FRç76V@¢76W'B&÷WG6–FRF†R6–ævÆRæWrGG&–'WFR"–â"Â"æ¦ö–â†w&FRç&V6öç2  ¦FVbFW7Eöf÷&Õö6öçG&öÅ÷&V¦V7G5÷Vç&VÆFVEöf÷&Õ÷&W7G'V7GW&R‚’ÓâæöæS ¢ÖWFFFÒ"#ÄÖWFFFö&¦V7CãÄ6FÆösãÄ6†–ÆDö&¦V7G2óãÂô6FÆösãÂôÖWFFFö&¦V7Câ ¢&6VÆ–æRÒ°¢ÔUDDD¢ÖWFFFÀ¢dõ$Ó¢€¢#Äf÷&ÓãÄ6öÖÖæG3ãÄ6öÖÖæBæÖSÕÂ$¶VWÂ"óãÂô6öÖÖæG3ãÄ6†–ÆD—FV×3â ¢#Ä–çWDf–VÆBæÖSÕÂ$æÖUÂ#ãÄFFFƒí	í­]­"äFW67&—F–öãÂôFFFƒãÂô–çWDf–VÆCâ ¢#Âô6†–ÆD—FV×3ãÂôf÷&Óâ ¢’æVæ6öFR‚’À¢Ð¢f–æÂÒ°¢ÔUDDD¢ÖWFFFÀ¢dõ$Ó¢€¢#Äf÷&ÓãÄ6öÖÖæG2óãÄ6†–ÆD—FV×3â ¢#Ä–çWDf–VÆBæÖSÕÂ$æÖUÂ#ãÄFFFƒí	í­]­"äFW67&—F–öãÂôFFFƒãÂô–çWDf–VÆCâ ¢#Ä–çWDf–VÆBæÖSÕÂ$vöÆFVä6öFUÂ#ãÄFFFƒí	í­]­"ä6öFSÂôFFFƒãÂô–çWDf–VÆCâ ¢#Âô6†–ÆD—FV×3ãÂôf÷&Óâ ¢’æVæ6öFR‚’À¢Ð ¢w&FRÒw&FU÷v÷&·76U÷6VÖçF–72€¢&f÷&Ò×6–×ÆRÖ6öçG&öÂ"À¢&6VÆ–æSÖ&6VÆ–æRÀ¢f–æÃÖf–æÂÀ¢ ¢76W'Bæ÷Bw&FRç76V@¢76W'B&÷WG6–FRF†R6–ævÆRæWr–çWDf–VÆB"–â"Â"æ¦ö–â†w&FRç&V6öç2  ¦FVbFW7Eö'W6–æW75÷'VÆU÷&V¦V7G5÷w&öæuö66UöÆ—FW&ÅöæEöW‡G&÷7FFVÖVçB‚’ÓâæöæS ¢&6VÆ–æRÒ´ÔôETÄS¢öÖöGVÆR…öfâ‚-	}Ý}]Ý]
M­-=²"Â}	-í}-"&&6VÆ–æR#²r’—Ð¢f–æÂÒ°¢ÔôETÄS¢öÖöGVÆR€¢öfâ€¢-	}Ý}]Ý]
M­-=²"À¢}	½í­½ÍÝòÒµÆåÇM	-í}-"$tôÄDTâÔ%U4”äU52#²rÀ¢¢¢Ð ¢w&FRÒw&FU÷v÷&·76U÷6VÖçF–72€¢&6öFRÖ'W6–æW72×'VÆR"À¢&6VÆ–æSÖ&6VÆ–æRÀ¢f–æÃÖf–æÂÀ¢ ¢76W'Bæ÷Bw&FRç76V@  ¦FVbFW7EöFW&—fVE÷fÇVU÷&WV—&W5öF—&V7E÷&W7VÇEög&öÕö–çWB‚’ÓâæöæS ¢&6VÆ–æRÒ´ÔôETÄS¢""'Ð¢f–æÂÒ°¢ÔôETÄS¢öÖöGVÆR€¢öfâ€¢-
=M-í-Â"À¢-	½í­½ÍÝòÒ	}Ý}]ÝR¢#µÆåÇM	-í}-"	½í­½ÍÝó²"À¢-	}Ý}]ÝR"À¢¢¢Ð ¢76W'Bæ÷Bw&FU÷v÷&·76U÷6VÖçF–72€¢&6öFRÖFW&—fVB×fÇVR"À¢&6VÆ–æSÖ&6VÆ–æRÀ¢f–æÃÖf–æÂÀ¢’ç76V@ 