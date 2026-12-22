"""Daily cloud collection. Only reviewed public-source records enter the public feed."""
import argparse
import json
import tempfile
from datetime import datetime
from pathlib import Path

from server import CYPRUS, Desk, SOURCES


def public_snapshot(desk):
    state = desk.snapshot()
    approved = {s['id'] for s in SOURCES}
    state['items'] = [item for item in state['items'] if item.get('source_id') in approved]
    for item in state['items']:
        item['history'] = [o for o in item['history'] if o['origin'] == 'automatic']
        if item['history']:
            item['price'] = item['history'][-1]['price']
        item.pop('is_subject', None)
    for key in ('csrf', 'storage'):
        state.pop(key, None)
    state['running'] = False
    state['public_demo'] = True
    state['schedule'] = 'Daily around 08:17 Asia/Nicosia; GitHub Actions scheduling is best effort'
    return state


def restore(desk, snapshot):
    with desk.db() as db:
        for item in snapshot.get('items', []):
            data = {k:v for k,v in item.items() if k not in ('history','kind','first_seen','last_seen')}
            db.execute('INSERT OR REPLACE INTO items VALUES(?,?,?,?,?)', (item['id'],item['kind'],json.dumps(data),item['first_seen'],item['last_seen']))
            for o in item.get('history', []):
                db.execute('INSERT OR IGNORE INTO observations VALUES(?,?,?,?,?,?)', (o['id'],item['id'],o['observed_at'],o['price'],o['origin'],o['source_url']))
        for key,data in snapshot.get('metrics',{}).items():
            value={k:v for k,v in data.items() if k!='checked_at'}
            db.execute('INSERT OR REPLACE INTO metrics VALUES(?,?,?)',(key,json.dumps(value),data['checked_at']))
        for source in snapshot.get('sources',[]):
            last=source.get('latest')
            if source.get('last_success') and (not last or last['status']!='ok'):
                db.execute('INSERT INTO source_runs(source_id,checked_at,status,message,count) VALUES(?,?,?,?,?)',(source['id'],source['last_success'],'ok','Restored last successful public check',0))
            if last:
                db.execute('INSERT INTO source_runs(source_id,checked_at,status,message,count) VALUES(?,?,?,?,?)',(source['id'],last['checked_at'],last['status'],last['message'],last['count']))
    if snapshot.get('last_finished'):
        desk.set_setting('last_started',snapshot['last_finished'])
        desk.set_setting('last_finished',snapshot['last_finished'])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--force',action='store_true')
    parser.add_argument('--output',default='public/state.json')
    args=parser.parse_args()
    output=Path(args.output)
    previous=json.loads(output.read_text()) if output.exists() else {}
    current=datetime.now(CYPRUS)
    last=previous.get('last_finished')
    # Two UTC trigger slots cover daylight saving. At most one scheduled cycle per Cyprus day.
    if not args.force and (current.hour<8 or (last and datetime.fromisoformat(last).astimezone(CYPRUS).date()>=current.date())):
        print('No collection due for this Cyprus day yet.')
        return
    with tempfile.TemporaryDirectory() as temp:
        desk=Desk(temp)
        restore(desk,previous)
        desk.run()
        snapshot=public_snapshot(desk)
        output.parent.mkdir(parents=True,exist_ok=True)
        target=output.with_suffix('.next.json')
        target.write_text(json.dumps(snapshot,ensure_ascii=False,separators=(',',':')))
        target.replace(output)
        successful=sum(1 for s in snapshot['sources'] if s.get('latest',{} ) and s['latest']['status']=='ok')
        print('Published %s public items; %s sources last checked successfully.'%(len(snapshot['items']),successful))


if __name__=='__main__':
    main()
