import copy
import json
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from unittest import TestCase
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase as DjangoTestCase
from django.urls import reverse
from django.utils import timezone
from fsrs import Card as MemoryCard, Rating, Scheduler
from learning import authoring, review, work
from learning.models import Attempt, Card, Deck, GenerationJob, Presentation, ScoredReview
from .test_learning import VOCAB, _fixture_words


class ContinuousPracticeMigrationTests(TestCase):
    def test_structured_fields_upgrade_and_reverse_preserve_all_legacy_rows(self):
        alias = "vocabulary_fields_migration_test"
        with tempfile.TemporaryDirectory() as folder:
            config = copy.deepcopy(connections["default"].settings_dict)
            config["NAME"] = str(Path(folder) / "legacy.sqlite3")
            connections.databases[alias] = config
            connection = connections[alias]
            try:
                old_target = [("learning", "0009_authoring_key")]
                executor = MigrationExecutor(connection); executor.migrate(old_target)
                old = executor.loader.project_state(old_target).apps
                user = old.get_model("auth", "User").objects.using(alias).create(username="learner", password="!")
                deck = old.get_model("learning", "Deck").objects.using(alias).create(owner_id=user.pk, name="Private")
                explanation = "/x/ (verb): A **definition**. [synonyms: example]"
                card = old.get_model("learning", "Card").objects.using(alias).create(deck_id=deck.pk,
                    kind="vocabulary", word="absorb", explanation=explanation, identity="original-identity",
                    collection="Forgot", fsrs={"unchanged": "memory"}, review_count=3, progress_version=3,
                    direction_block=["recognition", "production"], cue_direction="recognition")
                frozen = {"kind": "vocabulary", "explanation": explanation, "reference": "old reference"}
                presentation = old.get_model("learning", "Presentation").objects.using(alias).create(
                    user_id=user.pk, card_id=card.pk, source_version=1, progress_version=3, snapshot=frozen, budget=12)
                attempt = old.get_model("learning", "Attempt").objects.using(alias).create(
                    presentation_id=presentation.pk, action="speak", state="failed", transcript="fixed transcript")
                old.get_model("learning", "ScoredReview").objects.using(alias).create(
                    attempt_id=attempt.pk, card_id=card.pk, user_id=user.pk, grade="E", reviewed_at=timezone.now(),
                    next_due=card.due, snapshot=frozen, fsrs_log={"original": True}, budget=12)
                old.get_model("learning", "GenerationJob").objects.using(alias).create(
                    card_id=card.pk, source_version=1, state="failed", provenance={"original": True})
                names = ["Card", "Deck", "Presentation", "Attempt", "ScoredReview", "GenerationJob"]
                before = {name: list(old.get_model("learning", name).objects.using(alias).order_by("pk").values()) for name in names}
                target = [("learning", "0010_structured_vocabulary_details")]
                for state in [target, old_target, target]:
                    executor = MigrationExecutor(connection); executor.migrate(state)
                    apps = executor.loader.project_state(state).apps
                    for name in names:
                        rows = list(apps.get_model("learning", name).objects.using(alias).order_by("pk").values())
                        if name == "Card" and state == target:
                            self.assertIsNone(rows[0].pop("definition"))
                            self.assertEqual(rows[0].pop("pronunciations"), [])
                            self.assertIsNone(rows[0].pop("synonyms"))
                        self.assertEqual(rows, before[name])
                with connection.cursor() as cursor:
                    self.assertEqual(cursor.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    self.assertEqual(cursor.execute("PRAGMA foreign_key_check").fetchall(), [])
            finally:
                connection.close(); del connections[alias]; del connections.databases[alias]

    def test_highlight_positions_upgrade_preserves_examples_progress_and_frozen_history(self):
        alias="highlight_migration_test"
        with tempfile.TemporaryDirectory() as folder:
            config=copy.deepcopy(connections["default"].settings_dict)
            config["NAME"]=str(Path(folder)/"legacy.sqlite3")
            connections.databases[alias]=config;connection=connections[alias]
            try:
                old_target=[("learning","0007_retain_incomplete_directions")]
                executor=MigrationExecutor(connection);executor.migrate(old_target)
                old=executor.loader.project_state(old_target).apps
                user=old.get_model("auth","User").objects.using(alias).create(username="learner",password="!")
                deck=old.get_model("learning","Deck").objects.using(alias).create(owner_id=user.pk,name="Private")
                card=old.get_model("learning","Card").objects.using(alias).create(deck_id=deck.pk,kind="vocabulary",
                    word="compute",identity="compute",explanation="Calculate a result.",fsrs={"unchanged":"memory"},
                    review_count=3,progress_version=3,collection="Forgot",streak=2,direction_block=["recognition","production"])
                pair=old.get_model("learning","ExamplePair").objects.using(alias).create(card_id=card.pk,source_version=1,
                    target_sentence="🧮 We compute totals.",target_highlight="compute",native_sentence="我们计算总数。",native_highlight="计算")
                card.active_pair_id=card.cue_pair_id=pair.pk;card.cue_direction="recognition";card.save(using=alias)
                frozen={"kind":"vocabulary","source_version":1,"direction":"recognition","pair_id":pair.pk,
                    "question_html":'🧮 We <strong class="target-word">compute</strong> totals.',"question_text":pair.target_sentence}
                p=old.get_model("learning","Presentation").objects.using(alias).create(user_id=user.pk,
                    card_id=card.pk,source_version=1,progress_version=2,snapshot=frozen,budget=12)
                a=old.get_model("learning","Attempt").objects.using(alias).create(presentation_id=p.pk,
                    action="speak",state="assessed",grade="E",transcript="计算")
                old.get_model("learning","ScoredReview").objects.using(alias).create(attempt_id=a.pk,card_id=card.pk,
                    user_id=user.pk,grade="E",reviewed_at=timezone.now(),next_due=card.due,snapshot=frozen,fsrs_log={},duration=2,budget=12)
                old.get_model("learning","GenerationJob").objects.using(alias).create(card_id=card.pk,source_version=1,state="failed")
                names=["Card","ExamplePair","Presentation","Attempt","ScoredReview","GenerationJob"]
                before={name:list(old.get_model("learning",name).objects.using(alias).order_by("pk").values()) for name in names}
                before["ExamplePair"][0].update(target_highlight_start=5,native_highlight_start=2)
                target=[("learning","0008_example_highlight_positions")]
                for repeat in range(2):
                    executor=MigrationExecutor(connection);executor.migrate(target)
                    new=executor.loader.project_state(target).apps
                    for name in names:
                        self.assertEqual(list(new.get_model("learning",name).objects.using(alias).order_by("pk").values()),before[name])
                    if repeat==0:MigrationExecutor(connection).migrate(old_target)
                with connection.cursor() as cursor:
                    self.assertEqual(cursor.execute("PRAGMA integrity_check").fetchone()[0],"ok")
                    self.assertEqual(cursor.execute("PRAGMA foreign_key_check").fetchall(),[])
            finally:
                connection.close();del connections[alias];del connections.databases[alias]

    def test_direction_upgrade_relocks_only_incomplete_unheld_current_sources(self):
        alias="direction_migration_test"
        with tempfile.TemporaryDirectory() as folder:
            config=copy.deepcopy(connections["default"].settings_dict)
            config["NAME"]=str(Path(folder)/"legacy.sqlite3")
            connections.databases[alias]=config;connection=connections[alias]
            try:
                old_target=[("learning","0006_generation_execution_budget")]
                executor=MigrationExecutor(connection);executor.migrate(old_target)
                old=executor.loader.project_state(old_target).apps
                user=old.get_model("auth","User").objects.using(alias).create(username="learner",password="!")
                deck=old.get_model("learning","Deck").objects.using(alias).create(owner_id=user.pk,name="Private")
                Card=old.get_model("learning","Card");Pair=old.get_model("learning","ExamplePair")
                Presentation=old.get_model("learning","Presentation");Attempt=old.get_model("learning","Attempt")
                Review=old.get_model("learning","ScoredReview");Job=old.get_model("learning","GenerationJob")
                cases=[("partial","Normal","C",0,False,1,True),
                    ("forgot-a","Forgot","A",0,False,1,True),
                    ("forgot-b","Forgot","B",0,False,1,True),
                    ("forgot-c","Forgot","C",0,False,1,True),
                    ("first-success","Forgot","D",1,False,1,True),
                    ("second-success","Forgot","E",2,False,1,True),
                    ("complete-d","Normal","D",0,False,1,False),
                    ("complete-e","Normal","E",0,False,1,False),
                    ("held-forgot","Forgot","B",0,True,1,False),
                    ("held-partial","Normal","C",0,True,1,False),
                    ("revised-source","Normal","C",0,False,2,False),
                    ("unseen","Normal",None,0,False,1,False)]
                expected={}
                for n,(name,collection,grade,streak,held,version,restore) in enumerate(cases):
                    direction="recognition" if n%2==0 else "production"
                    other="production" if direction=="recognition" else "recognition"
                    block=[direction,other] if n%3==0 else [other,direction]
                    index=block.index(direction)
                    card=Card.objects.using(alias).create(deck_id=deck.pk,kind="vocabulary",word=name,
                        identity=name,explanation="Authored meaning.",source_version=version,progress_version=7,
                        collection=collection,streak=streak,fsrs={"unchanged":"memory"},review_count=int(grade is not None),
                        deferred_until=timezone.now()+timedelta(minutes=30),direction_block=block,direction_index=index+1)
                    pair=Pair.objects.using(alias).create(card_id=card.pk,source_version=version,
                        target_sentence="An original example.",target_highlight="example",
                        native_sentence="一个例子。",native_highlight="例子")
                    corrected=Pair.objects.using(alias).create(card_id=card.pk,source_version=version,
                        target_sentence="A corrected example.",target_highlight="example",
                        native_sentence="另一个例子。",native_highlight="例子",provenance={"corrects_pair_id":pair.pk})
                    card.active_pair_id=corrected.pk
                    if held:card.cue_pair_id=pair.pk;card.cue_direction=other
                    card.save(using=alias)
                    if grade:
                        frozen={"kind":"vocabulary","source_version":1,"direction":direction,"pair_id":pair.pk}
                        p=Presentation.objects.using(alias).create(user_id=user.pk,card_id=card.pk,
                            source_version=1,progress_version=6,snapshot=frozen,budget=12)
                        a=Attempt.objects.using(alias).create(presentation_id=p.pk,action="speak",state="assessed",grade=grade)
                        Review.objects.using(alias).create(attempt_id=a.pk,card_id=card.pk,user_id=user.pk,grade=grade,
                            reviewed_at=timezone.now(),next_due=card.due,snapshot=frozen,fsrs_log={},duration=2,budget=12)
                    if held:
                        Presentation.objects.using(alias).create(user_id=user.pk,card_id=card.pk,source_version=1,
                            progress_version=7,snapshot={"direction":other,"pair_id":pair.pk},budget=12)
                    Job.objects.using(alias).create(card_id=card.pk,source_version=version,mode="rotation",state="failed")
                    if restore:expected[card.pk]={"direction_index":index,"cue_direction":direction,"cue_pair_id":corrected.pk}
                names=["Deck","Card","ExamplePair","Presentation","Attempt","ScoredReview","GenerationJob"]
                before={name:list(old.get_model("learning",name).objects.using(alias).order_by("pk").values()) for name in names}
                for row in before["Card"]:row.update(expected.get(row["id"],{}))
                target=[("learning","0007_retain_incomplete_directions")]
                for repeat in range(2):
                    executor=MigrationExecutor(connection);executor.migrate(target)
                    new=executor.loader.project_state(target).apps
                    for name in names:
                        self.assertEqual(list(new.get_model("learning",name).objects.using(alias).order_by("pk").values()),before[name])
                    if repeat==0:MigrationExecutor(connection).migrate(old_target)
                with connection.cursor() as cursor:
                    self.assertEqual(cursor.execute("PRAGMA integrity_check").fetchone()[0],"ok")
                    self.assertEqual(cursor.execute("PRAGMA foreign_key_check").fetchall(),[])
            finally:
                connection.close();del connections[alias];del connections.databases[alias]

    def test_generation_migration_only_removes_queued_deadlines_and_preserves_failed_work(self):
        alias="generation_migration_test"
        with tempfile.TemporaryDirectory() as folder:
            config=copy.deepcopy(connections["default"].settings_dict)
            config["NAME"]=str(Path(folder)/"legacy.sqlite3")
            connections.databases[alias]=config;connection=connections[alias]
            try:
                executor=MigrationExecutor(connection);old_target=[("learning","0005_remove_examplepair_gloss")]
                executor.migrate(old_target);old=executor.loader.project_state(old_target).apps
                user=old.get_model("auth","User").objects.using(alias).create(username="learner",password="!")
                deck=old.get_model("learning","Deck").objects.using(alias).create(owner_id=user.pk,name="Private")
                card=old.get_model("learning","Card").objects.using(alias).create(deck_id=deck.pk,
                    kind="vocabulary",word="absorb",explanation="Take in liquid.",identity="absorb",ready=False,
                    fsrs={"unchanged":"memory"},review_count=3)
                Job=old.get_model("learning","GenerationJob")
                now=timezone.now()
                for state in ["queued","processing","failed","done"]:
                    Job.objects.using(alias).create(card_id=card.pk,source_version=1,state=state,
                        requested_at=now-timedelta(hours=1),deadline=now-timedelta(minutes=55),
                        provenance={"model":"previous-dispatch"} if state!="queued" else {})
                before=list(Job.objects.using(alias).order_by("pk").values())
                card_before=old.get_model("learning","Card").objects.using(alias).values().get(pk=card.pk)
                executor=MigrationExecutor(connection);target=[("learning","0006_generation_execution_budget")]
                executor.migrate(target);new=executor.loader.project_state(target).apps
                after=list(new.get_model("learning","GenerationJob").objects.using(alias).order_by("pk").values())
                for row in before:
                    row["started_at"]=None
                    if row["state"]=="queued":row["deadline"]=None
                self.assertEqual(after,before)
                self.assertEqual(new.get_model("learning","Card").objects.using(alias).values().get(pk=card.pk),card_before)
                with connection.cursor() as cursor:
                    self.assertEqual(cursor.execute("PRAGMA integrity_check").fetchone()[0],"ok")
                    self.assertEqual(cursor.execute("PRAGMA foreign_key_check").fetchall(),[])
            finally:
                connection.close();del connections[alias];del connections.databases[alias]

    def test_removing_generated_gloss_preserves_pair_and_frozen_history(self):
        alias="lexical_migration_test"
        with tempfile.TemporaryDirectory() as folder:
            config=copy.deepcopy(connections["default"].settings_dict)
            config["NAME"]=str(Path(folder)/"legacy.sqlite3")
            connections.databases[alias]=config
            connection=connections[alias]
            try:
                executor=MigrationExecutor(connection)
                old_target=[("learning","0004_continuous_practice")]
                executor.migrate(old_target)
                old=executor.loader.project_state(old_target).apps
                user=old.get_model("auth","User").objects.using(alias).create(username="learner",password="!")
                deck=old.get_model("learning","Deck").objects.using(alias).create(owner_id=user.pk,name="Private")
                card=old.get_model("learning","Card").objects.using(alias).create(deck_id=deck.pk,
                    kind="vocabulary",word="absorb",explanation="Soak up liquid and hold it.",identity="absorb",
                    target_language="English",native_language="Chinese",fsrs={"unchanged":"memory"},review_count=3)
                pair=old.get_model("learning","ExamplePair").objects.using(alias).create(card_id=card.pk,source_version=1,
                    target_sentence="The sponge absorbs the water.",target_highlight="absorbs",
                    native_sentence="海绵把水吸进去并留住了。",native_highlight="把水吸进去并留住了",gloss="吸进去并留住")
                card.active_pair_id=pair.pk;card.cue_pair_id=pair.pk;card.cue_direction="recognition";card.save(using=alias)
                frozen={"kind":"vocabulary","word":"absorb","reference":"吸进去并留住","gloss":"吸进去并留住"}
                presentation=old.get_model("learning","Presentation").objects.using(alias).create(user_id=user.pk,
                    card_id=card.pk,source_version=1,progress_version=0,snapshot=frozen,budget=18)
                attempt=old.get_model("learning","Attempt").objects.using(alias).create(presentation_id=presentation.pk,
                    action="speak",state="assessed",transcript="吸收",grade="C",reason="Original judgment.")
                old.get_model("learning","ScoredReview").objects.using(alias).create(attempt_id=attempt.pk,
                    card_id=card.pk,user_id=user.pk,grade="C",reviewed_at=timezone.now(),next_due=card.due,
                    snapshot=frozen,fsrs_log={},duration=2,budget=18)
                names=["Card","ExamplePair","Presentation","Attempt","ScoredReview"]
                before={name:list(old.get_model("learning",name).objects.using(alias).order_by("pk").values()) for name in names}
                before["ExamplePair"][0].pop("gloss")
                target=[("learning","0005_remove_examplepair_gloss")]
                executor=MigrationExecutor(connection);executor.migrate(target)
                new=executor.loader.project_state(target).apps
                for name in names:
                    self.assertEqual(list(new.get_model("learning",name).objects.using(alias).order_by("pk").values()),before[name])
            finally:
                connection.close()
                del connections[alias]
                del connections.databases[alias]

    def test_existing_progress_submissions_history_and_scope_survive_run_removal(self):
        alias="continuous_migration_test"
        with tempfile.TemporaryDirectory() as folder:
            config=copy.deepcopy(connections["default"].settings_dict)
            config["NAME"]=str(Path(folder)/"legacy.sqlite3")
            connections.databases[alias]=config
            connection=connections[alias]
            try:
                executor=MigrationExecutor(connection)
                old_target=[("learning","0003_attempt_error_category_attempt_retryable_and_more")]
                executor.migrate(old_target)
                old=executor.loader.project_state(old_target).apps
                User=old.get_model("auth","User")
                Deck=old.get_model("learning","Deck")
                Card=old.get_model("learning","Card")
                Run=old.get_model("learning","StudyRun")
                Presentation=old.get_model("learning","Presentation")
                Attempt=old.get_model("learning","Attempt")
                ScoredReview=old.get_model("learning","ScoredReview")
                Deferral=old.get_model("learning","Deferral")
                user=User.objects.using(alias).create(username="migration-learner",password="!")
                deck=Deck.objects.using(alias).create(owner_id=user.pk,name="Private legacy deck")
                scoped=Run.objects.using(alias).create(user_id=user.pk,deck_id=deck.pk,finished=True)
                unscoped=Run.objects.using(alias).create(user_id=user.pk)
                now=timezone.now()
                snapshot={"kind":"generic","direction":"generic","question_text":"Two plus two?",
                    "question_html":"Two plus two?","reference":"four","explanation":"Addition.","units":1,"language":""}

                def card(label):
                    return Card.objects.using(alias).create(deck_id=deck.pk,kind="generic",identity=label,
                        question=label,answer="four",explanation="Addition.",ready=True,due=now-timedelta(hours=1))

                def presentation(c,scope,version=None):
                    return Presentation.objects.using(alias).create(user_id=user.pk,run_id=scope.pk,card_id=c.pk,
                        source_version=c.source_version,progress_version=c.progress_version if version is None else version,
                        snapshot=snapshot,budget=12,clock_claimed=True)

                reviewed=card("Reviewed card")
                memory,log=Scheduler(enable_fuzzing=False).review_card(MemoryCard(card_id=reviewed.pk),Rating.Easy,
                    review_datetime=now-timedelta(days=1))
                reviewed.fsrs=json.loads(memory.to_json());reviewed.due=memory.due
                reviewed.review_count=1;reviewed.progress_version=1;reviewed.save(using=alias)
                graded=presentation(reviewed,scoped,version=0)
                assessed=Attempt.objects.using(alias).create(presentation_id=graded.pk,action="speak",state="assessed",
                    grade="E",reason="Complete fixture",transcript="four",duration=2,next_due=memory.due,
                    submitted_at=memory.last_review)
                scored=ScoredReview.objects.using(alias).create(attempt_id=assessed.pk,card_id=reviewed.pk,user_id=user.pk,
                    grade="E",reviewed_at=memory.last_review,next_due=memory.due,snapshot=snapshot,
                    fsrs_log=json.loads(log.to_json()),duration=2,budget=12)
                pending_card=card("Cached transcript")
                pending=presentation(pending_card,unscoped)
                failed=Attempt.objects.using(alias).create(presentation_id=pending.pk,action="speak",state="failed",
                    transcript="four",duration=3,audio_name="original.audio",submitted_at=now-timedelta(minutes=2),
                    audio_expires_at=now+timedelta(hours=23),deadline=now-timedelta(minutes=1),
                    asr_provenance={"model":"original-asr"})
                paused=card("Recent skip")
                skip=presentation(paused,scoped)
                skipped_at=now-timedelta(minutes=5)
                Attempt.objects.using(alias).create(presentation_id=skip.pk,action="skip",state="skipped",submitted_at=skipped_at)
                Deferral.objects.using(alias).create(run_id=scoped.pk,card_id=paused.pk)
                stale=presentation(reviewed,scoped,version=0)
                Attempt.objects.using(alias).create(presentation_id=stale.pk,action="speak",state="closed_unassessed")
                Deferral.objects.using(alias).create(run_id=scoped.pk,card_id=reviewed.pk)
                expired_card=card("Old skip")
                expired=presentation(expired_card,scoped)
                Attempt.objects.using(alias).create(presentation_id=expired.pk,action="skip",state="skipped",submitted_at=now-timedelta(hours=1))
                Deferral.objects.using(alias).create(run_id=scoped.pk,card_id=expired_card.pk)
                before={name:list(old.get_model("learning",name).objects.using(alias).order_by("pk").values())
                    for name in ["Card","Presentation","Attempt","ScoredReview"]}
                scopes={row["id"]:Run.objects.using(alias).get(pk=row["run_id"]).deck_id for row in before["Presentation"]}

                executor=MigrationExecutor(connection)
                target=[("learning","0004_continuous_practice")]
                executor.migrate(target)
                new=executor.loader.project_state(target).apps
                for name,rows in before.items():
                    after=list(new.get_model("learning",name).objects.using(alias).order_by("pk").values())
                    if name=="Presentation":
                        self.assertEqual({row["id"]:row["scope_deck_id"] for row in after},scopes)
                    for row in rows:row.pop("run_id",None)
                    for row in after:
                        row.pop("scope_deck_id",None);row.pop("deferred_until",None)
                    self.assertEqual(after,rows,name)
                NewCard=new.get_model("learning","Card")
                self.assertEqual(NewCard.objects.using(alias).get(pk=paused.pk).deferred_until,skipped_at+timedelta(minutes=30))
                self.assertIsNone(NewCard.objects.using(alias).get(pk=reviewed.pk).deferred_until)
                self.assertIsNone(NewCard.objects.using(alias).get(pk=expired_card.pk).deferred_until)
                tables=connection.introspection.table_names()
                self.assertNotIn("learning_studyrun",tables);self.assertNotIn("learning_deferral",tables)
                with connection.cursor() as cursor:
                    cursor.execute("PRAGMA foreign_key_check")
                    self.assertEqual(cursor.fetchall(),[])
            finally:
                connection.close()
                del connections[alias]
                del connections.databases[alias]


class AssessmentBudgetMigrationTests(TestCase):
    databases = "__all__"

    def test_request_anchored_budget_upgrade_invalidates_pending_only_on_the_migrated_connection(self):
        """0012 conservatively invalidates pending spoken attempts that predate the request-anchored
        budget — receipt, audio and history preserved, old claim rotated, only explicit Retry
        re-enters — through the executor's own connection, leaving other databases untouched."""
        alias="assessment_budget_migration_test"
        with tempfile.TemporaryDirectory() as folder, transaction.atomic():
            config=copy.deepcopy(connections["default"].settings_dict)
            config["NAME"]=str(Path(folder)/"legacy.sqlite3")
            connections.databases[alias]=config
            connection=connections[alias]
            try:
                # A current-contract pending attempt in the default database, seeded before any executor
                # state rendering so the historical registry never shadows the current model classes:
                # the executor migrates only the alias, and 0012 must not mutate another connection.
                owner=get_user_model().objects.create_user(username="current-learner-"+uuid.uuid4().hex[:10],password="!")
                current_deck=Deck.objects.create(owner=owner,name="Current")
                current_card=Card.objects.create(deck=current_deck,kind="generic",identity="current",
                    question="Current fixture?",answer="four",explanation="Addition.",ready=True)
                frozen={"kind":"generic","reference":"four","units":1,"question_text":"Two plus two?",
                    "direction":"generic","explanation":"Addition.","source_version":1}
                current_p=Presentation.objects.create(user=owner,card=current_card,source_version=1,
                    progress_version=0,snapshot=frozen,budget=12)
                now=timezone.now()
                Attempt.objects.create(presentation=current_p,action="speak",state="processing",
                    duration=2,audio_name="current.audio",submitted_at=now,deadline=now+timedelta(seconds=15),
                    audio_expires_at=now+timedelta(hours=23),claim=uuid.uuid4())
                default_models=(get_user_model(),Deck,Card,Presentation,Attempt,ScoredReview)
                default_before={model.__name__:list(model.objects.order_by("pk").values()) for model in default_models}
                executor=MigrationExecutor(connection)
                old_target=[("learning","0011_learner_preferences")]
                executor.migrate(old_target)
                old=executor.loader.project_state(old_target).apps
                user=old.get_model("auth","User").objects.using(alias).create(username="learner",password="!")
                deck=old.get_model("learning","Deck").objects.using(alias).create(owner_id=user.pk,name="Private")
                card=old.get_model("learning","Card").objects.using(alias).create(deck_id=deck.pk,kind="generic",
                    identity="two-plus-two",question="Two plus two?",answer="four",explanation="Addition.",ready=True,
                    due=now+timedelta(days=3),fsrs={"original":"memory"},review_count=1,progress_version=1,streak=1)
                presentation=old.get_model("learning","Presentation").objects.using(alias).create(user_id=user.pk,
                    card_id=card.pk,source_version=1,progress_version=1,snapshot=frozen,budget=12)
                legacy=old.get_model("learning","Attempt").objects.using(alias).create(presentation_id=presentation.pk,
                    action="speak",state="processing",duration=2,audio_name="processing.audio",transcript="original processing transcript",
                    asr_provenance={"model":"legacy-asr"},judge_provenance={"model":"legacy-judge"},
                    submitted_at=now-timedelta(minutes=1),audio_expires_at=now+timedelta(hours=23),
                    deadline=now+timedelta(seconds=300),claim=uuid.uuid4())
                submitted=old.get_model("learning","Attempt").objects.using(alias).create(
                    presentation_id=old.get_model("learning","Presentation").objects.using(alias).create(
                        user_id=user.pk,card_id=card.pk,source_version=1,progress_version=1,snapshot=frozen,budget=12).pk,
                    action="speak",state="submitted",duration=3,audio_name="submitted.audio",
                    submitted_at=now-timedelta(minutes=3),audio_expires_at=now+timedelta(hours=22),
                    deadline=now+timedelta(seconds=300),claim=uuid.uuid4())
                assessed_presentation=old.get_model("learning","Presentation").objects.using(alias).create(
                    user_id=user.pk,card_id=card.pk,source_version=1,progress_version=0,snapshot=frozen,budget=12)
                assessed=old.get_model("learning","Attempt").objects.using(alias).create(presentation_id=assessed_presentation.pk,
                    action="speak",state="assessed",duration=2,audio_name="assessed.audio",transcript="four",grade="D",
                    reason="Original feedback.",outcomes=[{"id":1,"outcome":"complete","reason":"Original feedback."}],
                    asr_provenance={"model":"original-asr"},judge_provenance={"model":"original-judge"},
                    next_due=now+timedelta(days=3),
                    submitted_at=now-timedelta(minutes=2),audio_expires_at=now+timedelta(hours=23),
                    deadline=now-timedelta(seconds=1),claim=uuid.uuid4())
                reviewed_at=now-timedelta(minutes=2)
                old.get_model("learning","ScoredReview").objects.using(alias).create(attempt_id=assessed.pk,
                    card_id=card.pk,user_id=user.pk,grade="D",reviewed_at=reviewed_at,next_due=now+timedelta(days=3),
                    snapshot=frozen,fsrs_log={"original":"review log"},duration=2,budget=12)
                old_attempts=old.get_model("learning","Attempt").objects.using(alias)
                pending_before={a.pk:old_attempts.values().get(pk=a.pk) for a in (legacy,submitted)}
                assessed_before=old_attempts.values().get(pk=assessed.pk)
                unchanged_names=("Deck","Card","Presentation","ScoredReview")
                unchanged_before={name:list(old.get_model("learning",name).objects.using(alias).order_by("pk").values())
                    for name in unchanged_names}
                executor=MigrationExecutor(connection)
                target=[("learning","0012_invalidate_legacy_pending_attempts")]
                executor.migrate(target)
                new=executor.loader.project_state(target).apps
                new_attempts=new.get_model("learning","Attempt").objects.using(alias)
                changed={"state","claim","deadline","error_stage","error","error_category","retryable"}
                for pk,before in pending_before.items():
                    after=new_attempts.values().get(pk=pk)
                    self.assertEqual((after["state"],after["error_stage"],after["error_category"],after["retryable"],after["deadline"]),
                        ("failed","timeout","timeout",True,None))
                    self.assertTrue(after["error"])
                    self.assertNotEqual(after["claim"],before["claim"])
                    self.assertEqual({k:v for k,v in after.items() if k not in changed},
                        {k:v for k,v in before.items() if k not in changed})
                self.assertEqual(new_attempts.values().get(pk=assessed.pk),assessed_before)
                self.assertEqual(len(unchanged_before["ScoredReview"]),1)
                for name in unchanged_names:
                    self.assertEqual(list(new.get_model("learning",name).objects.using(alias).order_by("pk").values()),
                        unchanged_before[name],name)
                for model in default_models:
                    self.assertEqual(list(model.objects.order_by("pk").values()),default_before[model.__name__],model.__name__)
                with connection.cursor() as cursor:
                    self.assertEqual(cursor.execute("PRAGMA integrity_check").fetchone()[0],"ok")
                    self.assertEqual(cursor.execute("PRAGMA foreign_key_check").fetchall(),[])
            finally:
                connection.close()
                del connections[alias]
                del connections.databases[alias]
                transaction.set_rollback(True)  # Also undo any accidental writes to the default database.


class RetiredGenericUpgradeTests(DjangoTestCase):
    """Upgrade fences for pre-migration Generic rows on the current schema; #43 deletes those rows
    and with them these cases. Seeded here because #42 reserves legacy row fixtures for this module."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("legacy-learner", password="test-password")
        self.deck = Deck.objects.create(owner=self.user, name="Inherited")
        self.client.force_login(self.user)

    def legacy_generic(self, **overrides):
        fields = dict(deck=self.deck, kind="generic", question="Legacy question?", answer="Legacy answer.",
            word="", explanation="An older style note.", target_language="English", native_language="Chinese",
            identity=format(next(_fixture_words), "064x"), ready=True, due=timezone.now()-timedelta(hours=1),
            review_count=3, fsrs={"due": "2026-01-01T00:00:00.000+00:00", "stability": 2.5, "difficulty": 5.0})
        fields.update(overrides)
        return Card.objects.create(**fields)

    def retired_presentation(self, card, state=None, expired=False):
        presentation = Presentation.objects.create(user=self.user, scope_deck=self.deck, card=card,
            source_version=card.source_version, progress_version=card.progress_version,
            snapshot={"kind": "generic", "direction": "generic", "reference": card.answer, "units": 1,
                      "explanation": "An older style note.", "question_html": "<p>Legacy question?</p>",
                      "reading_count": 15}, budget=12)
        if state in ("submitted", "processing"):
            now = timezone.now()
            Attempt.objects.create(presentation=presentation, action="speak", state=state, submitted_at=now,
                duration=3.0, audio_name="legacy.audio", audio_expires_at=now+timedelta(hours=1),
                deadline=now-timedelta(seconds=1) if expired else now+timedelta(seconds=15))
        elif state == "failed":
            # The shape the pre-upgrade expiry wrote: failed, retryable, rotated claim, past deadline.
            now = timezone.now()
            Attempt.objects.create(presentation=presentation, action="speak", state="failed", submitted_at=now,
                duration=3.0, audio_name="legacy.audio", audio_expires_at=now+timedelta(hours=1),
                deadline=now-timedelta(seconds=1), claim=uuid.uuid4(), retryable=True, error_stage="timeout",
                error_category="timeout", error="Processing expired. Retry this fixed input or continue unassessed.")
        return presentation

    def test_retired_generic_questions_never_reenter_practice(self):
        """Legacy rows stay unavailable; held legacy questions close unassessed without rescheduling."""
        legacy = self.legacy_generic()
        others = [self.legacy_generic(word=f"extra{index}") for index in range(3)]
        baselines = {card.pk: (card.due, card.deferred_until, card.review_count, card.fsrs) for card in [legacy, *others]}
        held = self.retired_presentation(legacy, state="submitted")
        attempt = held.attempt
        self.assertEqual(list(review.available(self.user, self.deck)), [])
        self.assertIsNone(review.next_question(self.user, self.deck))
        attempt.refresh_from_db(); held.refresh_from_db(); legacy.refresh_from_db()
        self.assertEqual(attempt.state, "closed_unassessed")
        self.assertTrue(held.invalidated)
        self.assertEqual((legacy.due, legacy.deferred_until, legacy.review_count, legacy.fsrs), baselines[legacy.pk])
        self.assertEqual(ScoredReview.objects.count(), 0)
        # Submit, retry and worker-claim paths fence through the same shared check.
        stale = self.retired_presentation(others[0])
        self.assertEqual(review.submit(stale, "speak", 2.0, "more.audio").state, "closed_unassessed")
        bare = self.retired_presentation(others[1])
        self.assertIsNone(review.restart(bare))
        bare.refresh_from_db()
        self.assertTrue(bare.invalidated)
        pending = self.retired_presentation(others[2], state="submitted")
        self.assertIsNone(work.claim_work())
        pending.attempt.refresh_from_db()
        self.assertEqual(pending.attempt.state, "closed_unassessed")
        for card in [legacy, *others]:
            card.refresh_from_db()
            self.assertEqual((card.due, card.deferred_until, card.review_count, card.fsrs), baselines[card.pk])
        self.assertEqual(ScoredReview.objects.count(), 0)

    def test_retired_generic_sources_stay_read_only(self):
        """Legacy edits are rejected at the authoring seam before reset or preparation."""
        legacy = self.legacy_generic()
        before = (legacy.source_version, legacy.progress_version, legacy.review_count, legacy.fsrs, legacy.identity)
        with self.assertRaisesMessage(ValidationError, "read-only"):
            authoring.save_card(self.deck, "vocabulary", {**VOCAB, "word": "legacy", "explanation": "Rewritten."}, legacy)
        legacy.refresh_from_db()
        self.assertEqual((legacy.source_version, legacy.progress_version, legacy.review_count, legacy.fsrs, legacy.identity), before)
        self.assertEqual(GenerationJob.objects.count(), 0)
        edit_url = reverse("card_edit", args=[self.deck.pk, legacy.pk])
        self.assertRedirects(self.client.get(edit_url), reverse("card", args=[legacy.pk]))
        self.client.post(edit_url, {"word": "legacy", "explanation": "Rewritten.",
            "target_language": "English", "native_language": "Chinese"})
        legacy.refresh_from_db()
        self.assertEqual((legacy.source_version, legacy.progress_version, legacy.review_count, legacy.fsrs), before[:4])
        self.assertEqual(GenerationJob.objects.count(), 0)

    def test_expired_retired_submission_closes_without_retry(self):
        """Direct status reload of an expired legacy submission closes unassessed; no retry or due time."""
        legacy = self.legacy_generic()
        before = (legacy.due, legacy.review_count, legacy.fsrs)
        presentation = self.retired_presentation(legacy, state="submitted", expired=True)
        response = self.client.get(reverse("status", args=[presentation.pk]))
        data = response.json()
        self.assertEqual(data["state"], "closed_unassessed")
        self.assertNotIn("Retry same input", data["back_html"])
        self.assertNotIn("Available again", data["back_html"])
        self.assertIn("Retired from practice", data["back_html"])
        presentation.attempt.refresh_from_db()
        self.assertEqual(presentation.attempt.state, "closed_unassessed")
        legacy.refresh_from_db()
        self.assertEqual((legacy.due, legacy.review_count, legacy.fsrs), before)
        self.assertIsNone(legacy.deferred_until)
        self.assertEqual(ScoredReview.objects.count(), 0)

    def test_pre_upgrade_failed_retired_submission_closes_without_retry(self):
        """A submission the old code already marked failed closes unassessed on direct reload;
        an unexpired processing row stops reporting 'Checking' the same way."""
        legacy = self.legacy_generic()
        before = (legacy.due, legacy.review_count, legacy.fsrs)
        failed_presentation = self.retired_presentation(legacy, state="failed")
        original_claim = failed_presentation.attempt.claim
        checking = self.retired_presentation(self.legacy_generic(word="checking"), state="processing")
        data = self.client.get(reverse("status", args=[failed_presentation.pk])).json()
        self.assertEqual(data["state"], "closed_unassessed")
        self.assertNotIn("Retry same input", data["back_html"])
        self.assertIn("Retired from practice", data["back_html"])
        failed_presentation.attempt.refresh_from_db()
        self.assertEqual(failed_presentation.attempt.state, "closed_unassessed")
        self.assertFalse(failed_presentation.attempt.retryable)
        self.assertNotEqual(failed_presentation.attempt.claim, original_claim)
        self.assertEqual(self.client.get(reverse("status", args=[checking.pk])).json()["state"],
            "closed_unassessed")
        legacy.refresh_from_db()
        self.assertEqual((legacy.due, legacy.review_count, legacy.fsrs), before)
        self.assertIsNone(legacy.deferred_until)
        self.assertEqual(ScoredReview.objects.count(), 0)

    def test_retired_detail_and_deck_rows_are_read_only(self):
        """The detail page shows a retired notice instead of preparation controls or due times."""
        legacy = self.legacy_generic()
        page = self.client.get(reverse("card", args=[legacy.pk])).content.decode()
        self.assertNotIn("Regenerate examples", page)
        self.assertNotIn("Current example pair", page)
        self.assertNotIn("Edit source", page)
        self.assertNotIn("Next practice", page)
        self.assertIn("no longer participates in practice", page)
        self.assertIn("Archive card", page)
        deck_page = self.client.get(reverse("deck", args=[self.deck.pk])).content.decode()
        self.assertNotIn("Next due", deck_page)
        self.assertIn("Retired · open to see history", deck_page)
