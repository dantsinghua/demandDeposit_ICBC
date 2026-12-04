"""Project explicit row edits over the immutable recognition of an unsubmitted file."""
from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
from . import rate_workbench_letters as val

FIELDS=('productName','productCode','bankAccount','paymentAccount')
ACTIONS=('editDraftAccount','deleteDraftAccount')


def locators(groups):
    # Unique printed account numbers survive recognition reordering and a later
    # recovery of a missing product code. For genuinely ambiguous rows require
    # the same printed fields and position; never borrow another holder's edit.
    rows=[(gi,pos,account) for gi,g in enumerate(groups) for pos,account in enumerate(g.get('accounts') or [])]
    counts=Counter(a.get('bankAccount') for _,_,a in rows)
    result={}
    for gi,pos,a in rows:
        number=a.get('bankAccount')
        values=['number',number] if number and counts[number]==1 else ['row',gi,pos,*[a.get(k) or '' for k in FIELDS]]
        result[a['accountId']]=sha256(val.json_text(values).encode()).hexdigest()
    return result


def _round_events(con,workspace,sid,path,digest,events):
    # Withdrawing just one receipt does not undo file-wide row edits if another
    # receipt for those bytes already exists. Withdrawing the last one ends the round.
    timeline=con.execute("""SELECT a.id,a.action,a.entity_id FROM sources s JOIN wb_audits a
        ON a.workspace_id=s.workspace_id AND a.entity_id=s.source_id
        WHERE s.workspace_id=? AND s.sha256=? COLLATE NOCASE AND s.relative_path=?
        AND a.action IN ('upload','discardDraft') ORDER BY a.id""",(workspace,digest,path)).fetchall()
    live=set();generations={};generation=0
    for sequence,action,owner in timeline:
        if action=='upload':
            if not live:generation=sequence
            generations[owner]=generation
            live.add(owner)
        else:
            live.discard(owner)
    selected=generations.get(sid,0)
    return [e for e in events if generations.get(e['entity_id'],0)==selected]


def state(con,workspace,sid,groups):
    source=con.execute("""SELECT s.sha256,s.relative_path,d.draft,d.active,d.pending FROM sources s
        JOIN wb_drafts d USING(workspace_id,source_id) WHERE s.workspace_id=? AND s.source_id=?""",(workspace,sid)).fetchone()
    if not source:return groups,1,{}
    events=list(con.execute("""SELECT a.id,a.entity_id,a.after_json FROM sources owner JOIN wb_audits a
        ON a.workspace_id=owner.workspace_id AND a.entity_id=owner.source_id
        WHERE owner.workspace_id=? AND owner.sha256=? COLLATE NOCASE AND owner.relative_path=? AND a.action IN ('editDraftAccount','deleteDraftAccount')
        AND NOT EXISTS(SELECT 1 FROM wb_audits done WHERE done.workspace_id=a.workspace_id
            AND done.entity_id=a.entity_id AND done.action='commitDraftRows' AND done.id>a.id) ORDER BY a.id""",
        (workspace,source['sha256'],source['relative_path'])))
    if events:events=_round_events(con,workspace,sid,source['relative_path'],source['sha256'],events)
    # Include the frozen payload: asynchronous recognition and rule upgrades invalidate an open editor too.
    revision=sha256(source['draft'].encode())
    revision.update(val.json_text([source['active'],source['pending'],[r['id'] for r in events]]).encode())
    version=int(revision.hexdigest()[:13],16)+1
    if not events:return groups,version,{}
    changes={}
    for e in events:
        row=json.loads(e['after_json'])
        entry=changes.setdefault(row['locator'],dict(fields={},anchors={},deleted=False,sources=set()))
        entry['sources'].add(row['sourceId'])
        entry['fields'].update(row.get('fields',{}))
        entry['anchors'].update(row.get('anchors',{}))
        entry['deleted']=entry['deleted'] or row.get('deleted',False)
    result=deepcopy(groups)
    applied={}
    original_groups=json.loads(source['draft']).get('groups') or []
    identities=locators(original_groups)
    for gi,group in enumerate(result):
        if gi>=len(original_groups):continue
        original=original_groups[gi]
        rows={a['accountId']:a for a in original.get('accounts',[])}
        members=[]
        for account in group.get('accounts',[]):
            aid=account['accountId']
            if aid not in rows:
                members.append(account);continue
            base=rows[aid]
            edit=changes.get(identities[aid])
            if edit is None:
                members.append(account);continue
            applied[aid]=dict(edit,groupId=group['groupId'],account=base)
            prefix=aid+'.'
            if edit['deleted']:
                group['anchors']=[a for a in group.get('anchors',[]) if not a['fieldKey'].startswith(prefix)]
                continue
            account.update(edit['fields'])
            members.append(account)
            anchors={v['fieldKey']:v for v in group.get('anchors',[])}
            for field,mark in edit['anchors'].items():
                anchors[prefix+field]=dict(mark,fieldKey=prefix+field)
            group['anchors']=list(anchors.values())
        group['accounts']=members
    return result,version,applied


def project(con,workspace,sid,groups):
    result,version,_=state(con,workspace,sid,groups)
    return result,version
