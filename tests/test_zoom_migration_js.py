"""Operator review sends exact plans and cannot repeat uncertain creates."""

import shutil
import unittest

from test_schedule_page_js import _run


@unittest.skipUnless(shutil.which("node"), "node not available")
class MigrationPageTests(unittest.TestCase):
    SETUP = """
    const before = {name: 'Class', destination_kind: 'vmr', vmr_alias: '60001',
      start_date:'2026-12-07', end_date:'2027-06-01', start_time:'09:00', end_time:'09:45',
      outside_participant_expected: false};
    const plan = {before, after: {...before, destination_kind:'external', external_mode:'direct'},
      meeting_request: {topic:'Class', host_email:'teacher@example.invalid'}, warnings:[]};
    const record = {token:'synthetic', state:'planned', plan, resource_policy:'Meetings retained'};
    const t = install({'/api/schedule/zoom-migrations/prepare':record});
    const mod = await import('./sentinel/static/js/pages/schedule/zoom_migration.js');
    mod.wireZoomMigration();
    t.byId('zm-series').value='1'; t.byId('zm-mode').value='create';
    t.byId('zm-topic').value='Class'; t.byId('zm-host').value='teacher@example.invalid';
    """

    def test_created_meeting_is_reviewed_before_switching_and_rollback_needs_review(self):
        result = _run(self.SETUP + """
        await t.byId('zm-form').dispatch('submit');
        const initial = t.byId('zm-review').textContent;
        t.routes['/api/schedule/zoom-migrations/synthetic/apply'] = {
          ...record, state:'meeting_ready', meeting:{meeting_id:'81234567890',crc:'81234567890@zoomcrc.com'},
          plan:{...plan, meeting:{meeting_id:'81234567890',crc:'81234567890@zoomcrc.com'}}};
        await t.byId('zm-apply').click();
        const afterCreate = t.byId('zm-review').textContent;
        const readyPlan = t.routes['/api/schedule/zoom-migrations/synthetic/apply'].plan;
        const rollback_plan = {before:plan.after,after:before};
        t.routes['/api/schedule/zoom-migrations/synthetic/apply'] = {
          ...record,state:'applied',plan:readyPlan,rollback_plan};
        await t.byId('zm-apply').click();
        const blocked = t.byId('zm-rollback').disabled;
        const appliedReview = t.byId('zm-review').textContent;
        t.routes['/api/schedule/zoom-migrations/synthetic/rollback-plan'] = {
          ...record,state:'applied',plan:readyPlan,rollback_plan};
        await t.byId('zm-rollback-plan').click();
        console.log(JSON.stringify({initial,afterCreate,blocked,
          appliedReview,rollbackReview:t.byId('zm-review').textContent,
          enabled:!t.byId('zm-rollback').disabled,
          applies:t.requests.filter(r=>r.url.endsWith('/apply')).map(r=>r.body.plan), plan,readyPlan}));
        """)
        self.assertIn("VMR 60001", result["initial"])
        self.assertIn("81234567890", result["afterCreate"])
        self.assertTrue(result["blocked"])
        self.assertTrue(result["enabled"])
        self.assertIn("Current schedule\n\nClass: Zoom", result["appliedReview"])
        self.assertIn("Proposed schedule\n\nClass: VMR", result["rollbackReview"])
        self.assertEqual(result["applies"], [result["plan"], result["readyPlan"]])

    def test_unknown_create_only_offers_recovery_and_preserves_the_reference(self):
        result = _run(self.SETUP + """
        await t.byId('zm-form').dispatch('submit');
        t.routes['/api/schedule/zoom-migrations/synthetic/apply'] = {
          ...record,state:'uncertain',recovery:'Do not create another meeting. Check the host account.'};
        await t.byId('zm-apply').click();
        console.log(JSON.stringify({disabled:t.byId('zm-apply').disabled,
          recover:!t.byId('zm-reconcile').disabled, text:t.byId('zm-review').textContent,
          token:t.byId('zm-token').value,
          stored:localStorage.getItem('sentinel.zoomMigration.reference')}));
        """)
        self.assertTrue(result["disabled"])
        self.assertTrue(result["recover"])
        self.assertIn("Do not create another meeting", result["text"])
        self.assertEqual(result["token"], result["stored"])

    def test_open_refreshes_new_classes_and_create_hides_existing_meeting(self):
        result = _run(self.SETUP + """
        t.routes['/api/schedule/series'] = {series:[{id:2,name:'Just created'}]};
        t.byId('zm-panel').open = true;
        await t.byId('zm-panel').dispatch('toggle');
        await t.byId('zm-mode').dispatch('change');
        console.log(JSON.stringify({choices:t.byId('zm-series').options.map(o=>o.textContent),
          existing:t.byId('zm-existing').style.display, creating:!t.byId('zm-new').hidden}));
        """)
        self.assertEqual(result, {"choices": ["Just created"], "existing": "none", "creating": True})

    def test_recovered_rollback_shows_restored_destination_and_retained_meeting(self):
        result = _run(self.SETUP + """
        t.routes['/api/schedule/zoom-migrations'] = {migrations:[{token:'old',series_name:'Class',
          state:'rolled_back',updated_at:'2026-12-04'}],next_before:null};
        t.routes['/api/schedule/zoom-migrations/old'] = {...record,token:'old',state:'rolled_back',
          rollback_plan:{before:plan.after,after:before},
          meeting:{meeting_id:'81234567890',settings_applied:{waiting_room:false}}};
        await t.byId('zm-find').click();
        t.byId('zm-saved').value='old';
        await t.byId('zm-load-saved').click();
        console.log(JSON.stringify({review:t.byId('zm-review').textContent,
          older:t.byId('zm-older').disabled,token:t.byId('zm-token').value,
          choice:t.byId('zm-saved').options[0].textContent}));
        """)
        self.assertIn("Class: rolled_back", result["choice"])
        self.assertIn("Restored schedule", result["review"])
        self.assertIn("Current schedule\n\nClass: VMR 60001", result["review"])
        self.assertIn("81234567890", result["review"])
        self.assertIn("waiting_room: false", result["review"])
        self.assertTrue(result["older"])
        self.assertEqual(result["token"], "old")
