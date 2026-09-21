from __future__ import annotations

import json

from ._types import EnterpriseStepResult
from .scenario import AcceptanceScenario, AcceptanceStepKind

_RESULT_MARKER = "ONEC_AI_STEP="
_MAX_EMITTED_OBSERVED_VALUE_CHARS = 1024
_SEMANTIC_STEP_TIMEOUT_MS = 60_000


def _compile_scenario(scenario: AcceptanceScenario) -> str:
    chunks = [
        "const emit=(step_id,passed,summary,observed_value=null)=>console.log('"
        + _RESULT_MARKER
        + "'+JSON.stringify({step_id,passed,summary,observed_value}));",
        "const assertion=(step_id,summary,observed_value=null)=>{"
        + "emit(step_id,false,summary,observed_value);"
        + "throw new Error('ONEC_AI_ASSERTION:'+step_id);};",
        "const stepTimeout=async(step_id,run)=>{let timer=null;try{return await Promise.race(["
        + "Promise.resolve().then(run),new Promise((_,reject)=>{timer=setTimeout(()=>"
        + "reject(new Error('ONEC_AI_STEP_TIMEOUT:'+step_id)),"
        + str(_SEMANTIC_STEP_TIMEOUT_MS)
        + ");})]);}finally{if(timer!==null)clearTimeout(timer);}};",
    ]
    for step in scenario.steps:
        sid = json.dumps(step.step_id, ensure_ascii=False)
        target = json.dumps(step.target, ensure_ascii=False)
        if step.kind is AcceptanceStepKind.WEB_CLIENT_READY:
            body = (
                f"{{const p=getPage();const ready=await p.evaluate(() => "
                f"Boolean(document.querySelector('#themesCell_theme_0')));"
                f"if(!ready) assertion({sid},'1C application shell not ready');"
                f"await getPageState();emit({sid},true,'web client ready');}}"
            )
        elif step.kind is AcceptanceStepKind.ASSERT_SECTION_PRESENT:
            body = (
                f"{{const s=await getSections();const t={target};"
                f"if(!s.sections.some(x=>x.name===t)) "
                f"assertion({sid},'required section not present');"
                f"emit({sid},true,'required section present');}}"
            )
        elif step.kind is AcceptanceStepKind.NAVIGATE_SECTION:
            body = (
                f"await navigateSection({target}); emit({sid},true,'section navigation completed');"
            )
        elif step.kind is AcceptanceStepKind.NAVIGATE_LINK:
            body = f"await navigateLink({target}); emit({sid},true,'navigation link opened');"
        elif step.kind is AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM:
            create_command = json.dumps("Создать", ensure_ascii=False)
            body = (
                f"await navigateLink({target}); "
                f"await clickElement({create_command}); "
                f"emit({sid},true,'object create form opening completed');"
            )
        elif step.kind is AcceptanceStepKind.ASSERT_COMMAND_PRESENT:
            body = (
                f"{{const raw=await getCommands();const t={target};"
                "const groups=Array.isArray(raw)?raw:[];"
                "const commands=groups.flatMap(v=>Array.isArray(v)?v:[v])"
                ".filter(v=>typeof v==='string');"
                "const norm=v=>String(v??'').trim().replace(/\\u00a0/g,' ')"
                ".replace(/[\\r\\n]+/g,' ').replace(/  +/g,' ')"
                ".replace(/ё/gi,'е').toLowerCase();"
                "const expected=norm(t);"
                f"if(!commands.some(v=>{{const n=norm(v);return n===expected||n.includes(expected);}}))"
                f" assertion({sid},'required command not present');"
                f"emit({sid},true,'required command present');}}"
            )
        elif step.kind is AcceptanceStepKind.OPEN_COMMAND:
            body = f"await openCommand({target}); emit({sid},true,'command opened');"
        elif step.kind is AcceptanceStepKind.CLICK_ELEMENT:
            body = f"await clickElement({target}); emit({sid},true,'element clicked');"
        elif step.kind is AcceptanceStepKind.SET_FIELD_VALUE:
            expected = json.dumps(step.expected, ensure_ascii=False)
            body = (
                f"{{const f=await getFormState();const t={target};const value={expected};"
                "const fields=f&&Array.isArray(f.fields)?f.fields:[];"
                "const field=fields.find(v=>v.name===t);"
                f"if(!field) assertion({sid},'required field not present');"
                "const p=getPage();"
                "const id=await p.evaluate(({form,name})=>{"
                "if(!Number.isInteger(form)) return null;"
                "const prefix='form'+form+'_';"
                "const selector='input.editInput[id^=\"'+prefix+'\"],textarea[id^=\"'+prefix+'\"]';"
                "const el=[...document.querySelectorAll(selector)].find(v=>"
                "v.offsetWidth>0&&v.id.slice(prefix.length).replace(/_i\\d+$/,'')===name);"
                "return el?el.id:null;},{form:f.form,name:t});"
                f"if(!id) assertion({sid},'required field input could not be resolved from DOM');"
                "const input=p.locator('#'+id);"
                "await input.fill(value);await input.press('Tab');"
                "const after=await getFormState();"
                "const updated=after&&Array.isArray(after.fields)"
                "?after.fields.find(v=>v.name===t):null;"
                f"if(!updated) assertion({sid},'updated field state is unavailable');"
                "const actual=String(updated.value??'');"
                f"const observed=actual.slice(0,{_MAX_EMITTED_OBSERVED_VALUE_CHARS});"
                f"if(actual!==value) assertion({sid},'field value was not applied',observed);"
                f"emit({sid},true,'field value set',observed);}}"
            )
        elif step.kind is AcceptanceStepKind.ASSERT_FIELD_USABLE:
            body = (
                f"{{const f=await getFormState();const t={target};"
                "const fields=f&&Array.isArray(f.fields)?f.fields:[];"
                "const field=fields.find(v=>v.name===t);"
                "if(!field){const names=fields.slice(0,12)"
                ".map(v=>String(v.name||'').slice(0,64)).filter(Boolean).join(',');"
                "const state='form='+String(f?.form??'none')"
                "+', formCount='+String(f?.formCount??'unknown')"
                "+', message='+String(f?.message||'').slice(0,160)"
                "+', fields='+names;"
                f"assertion({sid},'required field not present; '+state);}}"
                "const p=getPage();"
                "const x=await p.evaluate(({form,name})=>{"
                "if(!Number.isInteger(form)) return null;"
                "const prefix='form'+form+'_';"
                "const selector='input.editInput[id^=\"'+prefix+'\"],textarea[id^=\"'+prefix+'\"]';"
                "const el=[...document.querySelectorAll(selector)].find(v=>"
                "v.offsetWidth>0&&v.id.slice(prefix.length).replace(/_i\\d+$/,'')===name);"
                "if(!el)return null;"
                "return {disabled:Boolean(el.disabled),readonly:Boolean(el.readOnly)};"
                "},{form:f.form,name:t});"
                "if(!x||typeof x.disabled!=='boolean'||typeof x.readonly!=='boolean')"
                f"assertion({sid},'required field usability could not be attested from DOM');"
                f"if(x.disabled===true) assertion({sid},'required field is disabled');"
                f"if(x.readonly===true) assertion({sid},'required field is read-only');"
                f"emit({sid},true,'required field present and usable');}}"
            )
        elif step.kind is AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS:
            expected = json.dumps(step.expected, ensure_ascii=False)
            body = (
                f"{{const f=await getFormState();const t={target};const expected={expected};"
                "const fields=f&&Array.isArray(f.fields)?f.fields:[];"
                "const field=fields.find(v=>v.name===t);"
                f"if(!field) assertion({sid},'required field not present');"
                "const actual=String(field.value??'');"
                f"const observed=actual.slice(0,{_MAX_EMITTED_OBSERVED_VALUE_CHARS});"
                f"if(actual!==expected) assertion({sid},'field value differs from expected',observed);"
                f"emit({sid},true,'field value equals expected',observed);}}"
            )
        else:
            raise ValueError(f"unsupported Enterprise acceptance step: {step.kind.value}")
        chunks.append(
            f"try{{await stepTimeout({sid},async()=>{{" + body + "});}catch(e){"
            "const m=String(e?.message||e);"
            f"if(m.startsWith('ONEC_AI_STEP_TIMEOUT:'))"
            f"emit({sid},false,'semantic step timed out');"
            f"else if(!m.startsWith('ONEC_AI_ASSERTION:'))"
            f"emit({sid},false,'application/runtime error');throw e;}}"
        )
    return "\n".join(chunks) + "\n"


def _parse_web_test_output(
    stdout: str,
) -> tuple[tuple[EnterpriseStepResult, ...], bool, str] | None:
    try:
        outer = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(outer, dict) or not isinstance(outer.get("ok"), bool):
        return None
    output = outer.get("output", "")
    error = outer.get("error", "")
    if not isinstance(output, str) or not isinstance(error, str):
        return None
    steps: list[EnterpriseStepResult] = []
    for line in output.splitlines():
        if not line.startswith(_RESULT_MARKER):
            continue
        try:
            item = json.loads(line[len(_RESULT_MARKER) :])
            if not isinstance(item, dict):
                return None
            observed = item.get("observed_value")
            if observed is not None and not isinstance(observed, str):
                return None
            steps.append(
                EnterpriseStepResult(
                    step_id=item["step_id"],
                    passed=item["passed"],
                    summary=item["summary"],
                    observed_value=observed,
                )
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None
    return tuple(steps), outer["ok"], error
