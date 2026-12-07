"""Opt-in, paid real-provider checks using public hand-authored learning fixtures.

Generation checks run the full reviewed pipeline: one Generator call plus one Example Quality
Review call (accept/repair/replace) followed by deterministic validation. Raw generator outputs
are collected separately by scripts/probe_generation.py without --review."""
import argparse
import json
import sys
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from learning.providers import audio_assessment, generate, StageError


def snapshot(kind, direction, question, reference, explanation="", word="", units=1, language=""):
    return {"kind":kind,"direction":direction,"question_text":question,"reference":reference,"explanation":explanation,
            "word":word,"units":units,"language":language}


def run(audio_dir, task="all"):
    generic=snapshot("generic","generic","I had to [1] the meeting because I was [2].","call off; feeling unwell",units=2)
    recognition=snapshot("vocabulary","recognition","A misunderstanding stopped their conversation.","misunderstanding",
        "A problem caused by people understanding each other incorrectly.","misunderstanding",language="Chinese")
    postpone=snapshot("vocabulary","recognition","We postponed the meeting from Monday to Friday.","postpone",
        "Reschedule specifically to a later time, without cancelling.","postpone",language="Chinese")
    bank=snapshot("vocabulary","production","我们坐在河岸上。","bank","Land beside a river, not a financial institution.","bank",language="English")
    cases=[("GENERIC-MULTI",generic,"call off, feeling unwell",["complete","complete"]),
           ("GENERIC-TARGET-LIVE",generic,"cancel, feeling unwell",["partial","complete"]),
           ("GENERIC-SENTENCE",generic,"I had to call off the meeting because I was feeling unwell.",["complete","complete"]),
           ("RECOGNITION-CHINESE",recognition,"彼此理解错了",["complete"]),
           ("RECOGNITION-SPANISH",{**recognition,"language":"Spanish"},"entenderse mal",["complete"]),
           ("RECOGNITION-SPANISH-CHINESE",{**recognition,"word":"malentendido","question_text":"Un malentendido interrumpió la conversación."},"误会",["complete"]),
           ("PARTIAL-MEANING",postpone,"改时间",["partial"]),
           ("WRONG-MEANING",postpone,"取消",["incorrect"]),
           ("PRODUCTION-TARGET",{**bank,"reference":"misunderstanding","word":"misunderstanding","question_text":"一个小小的误会打断了谈话。","explanation":"People understood each other incorrectly."},"misunderstanding",["complete"]),
           ("PRODUCTION-SUBSTITUTE",bank,"shore",["partial"]),
           ("PRODUCTION-WRONG-SENSE",bank,"financial institution",["incorrect"]),
           ("PRODUCTION-SPANISH",{**recognition,"direction":"production","question_text":"一个误会打断了谈话。","reference":"malentendido","word":"malentendido","language":"Spanish"},"malentendido",["complete"]),
           ("PRODUCTION-SPELL-LEST",{**bank,"reference":"lest","word":"lest","question_text":"他把钥匙收好了，以免它丢了。","explanation":"For fear that something might happen."},"L-E-S-T",["complete"]),
           ("PRODUCTION-MISSPELL-LEST",{**bank,"reference":"lest","word":"lest","question_text":"他把钥匙收好了，以免它丢了。","explanation":"For fear that something might happen."},"L-E-T",["incorrect"]),
           ("PRODUCTION-SPELL-SUBSTITUTE",bank,"S-H-O-R-E",["partial"])]
    lexical = [
        ("shrink","The balloon shrank as the air leaked out.","To become smaller in size or amount.","缩小"),
        ("absorb","The sponge absorbs the water.","If something absorbs liquid, it soaks it up and holds it.","吸收"),
        ("adventure","We had an exciting adventure in the mountains last weekend.","An exciting, unusual, sometimes risky journey or experience.","探险"),
        ("abnormal","His answer was abnormal, so the teacher asked him to explain it.","Different from what is usual or expected, especially in a strange or worrying way.","异常"),
        ("adopt","They decided to adopt a child.","Legally take another person's child into your family and raise them as your own.","收养"),
        ("account","I keep my money in a bank account.","An arrangement with a bank to keep money there and take some out when needed.","账户")]
    lexical_snapshots={}
    for word,question,explanation,response in lexical:
        context=snapshot("vocabulary","recognition",question,word,explanation,word,language="Chinese")
        lexical_snapshots[word]=context
        cases.append(("LEXICAL-"+word.upper(),context,response,["complete"]))
    absorb=lexical_snapshots["absorb"]
    # Pair the same spoken target across directions: recognition must not become a reading test.
    for word,spoken,meaning,question,native_question,explanation in [
        ("absorb","absorbed","吸收","The sponge absorbed the water.","海绵吸收了水。",absorb["explanation"]),
        ("postpone","postponed","推迟","We postponed the meeting from Monday to Friday.",
         "我们把会议从周一推迟到了周五。",postpone["explanation"]),
        ("misunderstanding","misunderstanding","误会","A misunderstanding stopped their conversation.",
         "一个误会打断了他们的谈话。",recognition["explanation"])]:
        context={**snapshot("vocabulary","recognition",question,word,explanation,word,language="Chinese"),
                 "target_language":"English","native_language":"Chinese",
                 "target_highlight":spoken,"highlight_start":question.index(spoken)}
        cases.append(("RECOGNITION-REPEATED-"+spoken.upper(),context,spoken,["incorrect"]))
        cases.append(("PRODUCTION-REPEATED-"+spoken.upper(),
            {**context,"direction":"production","question_text":native_question,"language":"English",
             "native_highlight":meaning,"highlight_start":native_question.index(meaning)},spoken,["complete"]))
    cases.extend([
        ("LEGACY-ABSORB",{**absorb,"reference":"海绵把水吸进去并留在里面。","gloss":"海绵把水吸进去并留在里面。",
            "native_highlight":"把水吸进去并留住了","target_highlight":"absorbs"},"吸收",["complete"]),
        ("LEXICAL-ABSORB-SPANISH",{**absorb,"language":"Spanish"},"absorber",["complete"]),
        ("COMPLETE-MEANING",postpone,"推迟",["complete"]),
        ("PRODUCTION-ABNORMAL-SUBSTITUTE",{**lexical_snapshots["abnormal"],"direction":"production","question_text":"他的回答很异常，所以老师让他解释一下。","language":"English"},"weird",["partial"])])
    # Supply genuine accent and incomplete-word recordings; a synthetic voice cannot establish microphone or accent accuracy.
    for word,question,highlight,explanation,malformed in [
        ("privy","只有我姐姐和律师知道内情。","知道内情","Having knowledge of private or secret information.",None),
        ("tinker","一位走街串巷的修补匠主动提出修理我们的旧水壶。","修补匠",
         "A person who travels from place to place repairing household items or utensils.",None),
        ("mortal","即使最健康的人也会死。","会死","Capable of dying or subject to death.",None),
        ("dissect","在生物课上，老师解剖了一片叶子。","解剖","Cut apart to examine the internal structure.",None),
        ("neuroticism","他的神经质常常让他对小事反应过度。","神经质",
         "A personality trait involving anxiety and emotional instability.","neurocism"),
        ("responsibility","照顾孩子是他的责任。","责任","A duty to take care of someone or something.","responsity")]:
        context={**snapshot("vocabulary","production",question,word,explanation,word,language="English"),
                 "native_highlight":highlight,"highlight_start":question.index(highlight),
                 "target_language":"English","native_language":"Chinese"}
        cases.append(("PRODUCTION-WORD-ONLY-"+word.upper(),context,word,["complete"]))
        if word == "dissect":
            cases.append(("PRODUCTION-INFLECTED-DISSECT",context,"dissected",["complete"]))
            cases.append(("PRODUCTION-WRONG-WORD-DISSECT",context,"insect",["incorrect"]))
        if malformed:
            cases.append(("PRODUCTION-INCOMPLETE-"+word.upper(),context,malformed,["incorrect"]))
            cases.append(("PRODUCTION-ACCENTED-"+word.upper(),context,word,["complete"]))
    results=[]
    def check(name, action, expected=None):
        started=time.monotonic()
        try:
            data,profile=action()
            observed=[u["outcome"] for u in data] if isinstance(data,list) else None
            passed=expected is None or observed==expected
            record={"name":name,"status":"passed" if passed else "needs-review","seconds":round(time.monotonic()-started,2),
                    "expected":expected,"result":data,"profile":profile}
        except StageError as error:
            record={"name":name,"status":"blocked","seconds":round(time.monotonic()-started,2),"stage":error.stage,"message":str(error)}
        results.append(record); print(name,record["status"],record["seconds"],flush=True)
    for name,context,expected_utterance,expected in cases if task in ["all", "audio"] else []:
        audio_path=audio_dir/(name+".wav") if audio_dir else None
        if audio_path is None or not audio_path.is_file():
            results.append({"name":name,"status":"missing-audio","expected":expected,
                "expected_utterance":expected_utterance,"result":None,"profile":None})
            print(name,"missing-audio",flush=True); continue
        def probe(context=context,audio_path=audio_path):
            units,profile=audio_assessment(context,audio_path)
            return units,{**profile,"expected_utterance":expected_utterance}
        check(name,probe,expected)
    for target,native,word in ([("English","Chinese","misunderstanding"),("English","Spanish","misunderstanding"),("Spanish","Chinese","malentendido")] if task in ["all", "generator"] else []):
        check("GENERATOR-"+target+"-"+native,lambda t=target,n=native,w=word:generate({"word":w,"target_language":t,"native_language":n,
            "explanation":"A disagreement or problem caused when people do not understand each other correctly."}))
    initial = next((r.get("result") for r in results if r["name"] == "GENERATOR-English-Chinese" and r["status"] == "passed"), None)
    if initial:
        check("GENERATOR-ROTATION", lambda:generate({"word":"misunderstanding", "target_language":"English", "native_language":"Chinese",
            "explanation":"A disagreement or problem caused when people do not understand each other correctly.", "previous_pair":initial}))
    if task in ["all", "generator"]:
        for word,question,explanation,response in lexical:
            check("GENERATOR-LEXICAL-"+word.upper(),lambda w=word,e=explanation:generate({"word":w,
                "target_language":"English","native_language":"Chinese","explanation":e}))
        for word,explanation in [("abrupt","An abrupt change or action is very sudden, often unpleasantly so."),
                                 ("absorptive","Having the ability or capacity to absorb liquid.")]:
            check("GENERATOR-WORD-CLASS-"+word.upper(),lambda w=word,e=explanation:generate({"word":w,
                "target_language":"English","native_language":"Chinese","explanation":e}))
    return {"status":"passed" if all(r["status"]=="passed" for r in results) else "needs-review", "results":results,
            "limits":"Representative fixtures only; each audio case requires audio_dir/<CASE>.wav recorded speech and pauses on missing files. Generation checks include the Example Quality Review; reviewer verdicts are not linguistic ground truth. Structural generation checks require sense/alignment review; synthetic audio is not physical-microphone or broad language-accuracy evidence. Judgment-only output has no transcript; feedback and grading disagreements require human review."}


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live",action="store_true",help="Acknowledge that these calls use configured provider credentials and incur charges.")
    parser.add_argument("--audio-dir",type=Path,help="Directory of case-named recordings, e.g. GENERIC-MULTI.wav for spoken answers.")
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--task",choices=["all", "audio", "generator"],default="all")
    options=parser.parse_args()
    if not options.live: parser.error("Pass --live to run paid model calls.")
    report=run(options.audio_dir, options.task)
    options.output.parent.mkdir(parents=True,exist_ok=True)
    options.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n")
    raise SystemExit(0 if report["status"]=="passed" else 1)
