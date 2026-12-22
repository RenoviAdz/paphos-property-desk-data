import json
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

import collectors
from server import Desk, CYPRUS

UNIT_HTML = '''<html><script>€99999999</script><div>Property ID</div><div>A101</div>
<div>Price</div><div>€565,000</div><div>Property Size</div><div>129 sqm</div>
<div>Bedrooms</div><div>2</div><div>Property Type</div><div>Apartments</div>
<div>Property Status</div><div>For Sale</div></html>'''
SOURCE = {'id': 'test', 'name': 'Test flat', 'project': 'Test project', 'area': 'Kato Paphos',
          'url': 'https://www.pafilia.com/test/'}


class CollectorTests(unittest.TestCase):
    def test_euro_separators_and_refuse_missing_or_ambiguous_prices(self):
        self.assertEqual(collectors.money('€565.000 + VAT'), 565000)
        self.assertEqual(collectors.money('From €1,090,000 + VAT'), 1090000)
        for value in ('POA', '€19.95'):
            with self.assertRaises(collectors.SourceError):
                collectors.money(value)

    def test_unit_uses_named_price_and_identity_not_other_currency_on_page(self):
        unit = collectors.parse_unit(UNIT_HTML, SOURCE)
        self.assertEqual(unit['price'], 565000)
        self.assertEqual(unit['reference'], 'A101')
        self.assertEqual(unit['vat'], 'unknown')
        self.assertEqual(unit['area_basis'], 'developer property size')
        singular = UNIT_HTML.replace('Bedrooms', 'Bedroom').replace('<div>2</div>', '<div>1</div>')
        self.assertEqual(collectors.parse_unit(singular, SOURCE)['bedrooms'], 1)
        with self.assertRaises(collectors.SourceError):
            collectors.parse_unit(UNIT_HTML.replace('Property ID', 'Reference changed'), SOURCE)

    def test_catalogue_excludes_other_cities_and_deduplicates_repeated_cards(self):
        card = '<article data-property-id="1" data-track-property="Example"><h3>Example</h3><div>Paphos</div><div>From €265,000 + VAT</div></article>'
        result = collectors.parse_catalogue(card + card + card.replace('Paphos', 'Limassol').replace('id="1"', 'id="2"'), SOURCE)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['price'], 265000)
        self.assertIn('unverified', result[0]['stage'])

    def test_only_reviewed_https_sources_can_be_fetched(self):
        for url in ['http://www.pafilia.com/', 'https://127.0.0.1/', 'https://www.bazaraki.com/', 'https://www.pafilia.com:8080/', 'https://user@www.pafilia.com/']:
            with self.assertRaises(collectors.SourceError):
                collectors.check_url(url)
        collectors.check_url(SOURCE['url'])

    def test_robots_failure_is_not_silently_ignored(self):
        collectors.ROBOTS.clear()
        with patch.object(collectors, 'request', side_effect=collectors.SourceError('HTTP 403')):
            with self.assertRaisesRegex(collectors.SourceError, 'robots policy'):
                collectors.fetch(SOURCE['url'])

    def test_permits_query_selects_monthly_pafos_units_and_preserves_missing(self):
        dimensions = [('MONTH', ['1','2'], ['2026M01','2026M02']), ('DISTRICT',['0','1'],['Lefkosia','Pafos']),
                      ('URBAN/RURAL',['0'],['Total']),('MEASUREMENT',['0'],['Number']),
                      ('REFERENCE PERIOD',['0'],['Monthly data']),('NUMBER/AREA/VALUE/DWELLING UNITS',['3'],['Dwelling units'])]
        meta={'variables':[dict(code=c,values=v,valueTexts=t) for c,v,t in dimensions]}
        def fake(url, data=None):
            if data is None:
                return json.dumps(meta).encode()
            query=json.loads(data)['query']
            self.assertEqual(query[1]['selection']['values'], ['1'])
            return json.dumps({'columns':[{'code':'MONTH'}], 'data':[{'key':['1'],'values':['123']},{'key':['2'],'values':['..']}]}).encode()
        result=collectors.permits('unused', fake)
        self.assertEqual(result['series'], [{'period':'2026M01','value':123.0},{'period':'2026M02','value':None}])

    def test_domenica_matches_available_units_not_reserved_or_project_range(self):
        html='''<nav>Location</nav><div>Do not use the navigation label</div><div>Status</div><div>Available For Sale</div><div>Construction Stage</div><div>Off Plan</div>
        <div>Location</div><div>Universal, Pafos</div><div>Price Range</div><div>€270k - €430k</div>
        <article data-unit-key="101"><span class="studio-unit-status">Available For Sale</span><div>2 Bed</div><div>Internal Covered</div><div>76 m2</div></article>
        <article data-unit-key="102"><span class="studio-unit-status">Reserved</span><div>2 Bed</div><div>Internal Covered</div><div>76 m2</div></article>
        <script>key:"101",description:"2 Bed | Price: €380.000";key:"102",description:"2 Bed | Price: €300.000"</script>'''
        project,units=collectors.parse_domenica(html,SOURCE)
        self.assertEqual(project['price'],270000)
        self.assertEqual(len(units),1)
        self.assertEqual(units[0]['price'],380000)
        self.assertEqual(units[0]['size'],76)
        self.assertEqual(units[0]['area_basis'],'internal')
        self.assertEqual(units[0]['area'],'Universal')
        self.assertEqual(units[0]['vat'],'unknown')
        with self.assertRaisesRegex(collectors.SourceError,'Conflicting'):
            collectors.parse_domenica(html+'<script>key:"101",description:"Price: €390.000"</script>',SOURCE)

    def test_public_export_excludes_private_entries_paths_and_tokens(self):
        from cloud_refresh import public_snapshot
        with tempfile.TemporaryDirectory() as path:
            desk=Desk(path)
            desk.manual_item({'name':'Private flat','area':'Universal','price':275000,'size':90,'bedrooms':2})
            snapshot=public_snapshot(desk)
            self.assertNotIn('storage',snapshot)
            self.assertNotIn('csrf',snapshot)
            self.assertFalse(any(x.get('source_id')=='manual' for x in snapshot['items']))


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.desk=Desk(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_observations_survive_restart_and_backdated_manual_entry_does_not_change_latest(self):
        item=collectors.parse_unit(UNIT_HTML,SOURCE)
        self.desk.save_item(item,'unit','2026-12-20T12:00:00+00:00')
        self.desk.manual_observation({'id':item['id'],'date':'2020-01-01','price':600000})
        self.desk.manual_observation({'id':item['id'],'date':'2020-01-01','price':610000})
        restart=Desk(self.temp.name)
        unit=next(x for x in restart.snapshot()['items'] if x['kind']=='unit')
        self.assertEqual(unit['price'],565000)
        self.assertEqual(len(unit['history']),2)
        self.assertEqual(unit['history'][0]['price'],610000)

    def test_failed_checks_preserve_previous_observations(self):
        self.desk.save_item(collectors.parse_unit(UNIT_HTML,SOURCE),'unit','2026-12-20T12:00:00+00:00')
        with patch('server.SOURCES',[SOURCE | {'kind':'unit'}]),patch.object(collectors,'fetch',side_effect=collectors.SourceError('HTTP 403')):
            self.desk.run()
        unit=next(x for x in self.desk.snapshot()['items'] if x['kind']=='unit')
        self.assertEqual(len(unit['history']),1)
        self.assertEqual(unit['price'],565000)
        with self.desk.db() as db:
            self.assertEqual(db.execute('SELECT status FROM source_runs').fetchone()[0],'error')

    def test_schedule_in_cyprus_and_daily_restart_catchup(self):
        morning=datetime(2026,12,22,7,30,tzinfo=CYPRUS)
        self.assertEqual(self.desk.next_due(morning).hour,8)
        self.desk.set_setting('last_started','2026-12-22T05:00:00+00:00')
        self.assertEqual(self.desk.next_due(morning).day,23)
        self.desk.set_setting('last_started','2026-12-21T07:00:00+00:00')
        afternoon=datetime(2026,12,22,15,0,tzinfo=CYPRUS)
        self.assertLess(self.desk.next_due(afternoon),afternoon)

    def test_manual_rejects_nonfinite_price_and_unsafe_link(self):
        data={'name':'Test','area':'Universal','price':275000,'size':90,'bedrooms':2}
        for patch_data in [{'price':'NaN'},{'url':'javascript:alert(1)'},{'bedrooms':2.5}]:
            with self.assertRaises(ValueError):
                self.desk.manual_item(data | patch_data)

    def test_missing_after_success_retains_history_and_does_not_claim_sale(self):
        unit = collectors.parse_unit(UNIT_HTML,SOURCE)
        self.desk.save_item(unit,'unit','2026-12-20T12:00:00+00:00')
        self.desk.mark_missing('test',set())
        item = next(x for x in self.desk.snapshot()['items'] if x['kind']=='unit')
        self.assertEqual(item['monitoring_state'],'not_seen_this_check')
        self.assertEqual(item['advert_status'],'For Sale')
        self.assertEqual(len(item['history']),1)


class HTTPTests(unittest.TestCase):
    def test_loopback_api_rejects_forged_host_and_unauthorised_writes_then_persists_valid_record(self):
        import http.client
        import threading
        from http.server import ThreadingHTTPServer
        from server import Handler
        with tempfile.TemporaryDirectory() as path:
            server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
            server.desk=Desk(path)
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            try:
                client=http.client.HTTPConnection('127.0.0.1',server.server_port)
                with patch.object(Handler,'log_message'):
                    client.request('GET','/api/state',headers={'Host':'attacker.example'})
                    result=client.getresponse();self.assertEqual(result.status,403);result.read()
                    client.request('POST','/api/listings',body='{}',headers={'Content-Type':'application/json'})
                    result=client.getresponse();self.assertEqual(result.status,403);result.read()
                    client.request('GET','/api/state')
                    result=client.getresponse();self.assertEqual(result.status,200);token=json.loads(result.read())['csrf']
                    data=json.dumps({'name':'Test-only flat','area':'Universal','price':275000,'size':90,'bedrooms':2})
                    client.request('POST','/api/listings',body=data,headers={'Content-Type':'application/json','X-Desk-Token':token})
                    result=client.getresponse();self.assertEqual(result.status,200);result.read()
                    client.request('GET','/api/state')
                    result=client.getresponse();record=json.loads(result.read())
                    self.assertEqual(len([x for x in record['items'] if x['kind']=='unit']),1)
                client.close()
            finally:
                server.shutdown();server.server_close();thread.join()


if __name__ == '__main__':
    unittest.main()
