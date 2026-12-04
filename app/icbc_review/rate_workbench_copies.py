"""Resolve operator changes made on different receipts for the same original file."""
from collections import Counter, defaultdict
import json
from uuid import UUID, uuid5
from .rate_workbench_store import FORMATS, WorkbenchStore, _business_terms, _manual_changes, _recognition_before_create

ACCOUNT_FIELDS = ('productName','productCode','bankAccount','paymentAccount','openingBank')


def _receipt_timeline(con,workspace,source_ids,letter_ids):
    """A committed upload belongs to its round even when recognition finishes later."""
    received={}; created={}; members={}
    keys=list(source_ids|letter_ids)
    for pos in range(0,len(keys),400):
        batch=keys[pos:pos+400];marks=','.join('?' for _ in batch)
        for seq,action,ident,accounts in con.execute("""SELECT id,action,entity_id,
                CASE WHEN action='create' THEN json_extract(after_json,'$.accounts') END FROM wb_audits
                WHERE workspace_id=? AND action IN ('upload','create') AND entity_id IN ("""+marks+") ORDER BY id",(workspace,*batch)):
            if action=='upload':received[ident]=seq
            else:
                created[ident]=seq
                members[ident]=[a['accountId'] for a in json.loads(accounts or '[]')]
    return received,created,members


def load(con, workspace, *, lid=None, as_of=None):
    """Use original group/account IDs to bind actual edits. Names and working account numbers may change."""
    args=[workspace];scope=''
    if lid:
        source=con.execute("""SELECT source_id FROM letters WHERE workspace_id=? AND letter_id=?
            UNION ALL SELECT owner FROM wb_tombstones WHERE workspace_id=? AND kind='letter' AND id=? LIMIT 1""",
                           (workspace,lid,workspace,lid)).fetchone()
        if not source:return {},{}
        scope=' AND s.sha256=(SELECT sha256 FROM sources WHERE workspace_id=? AND source_id=?) COLLATE NOCASE'
        args.extend((workspace,source[0]))
    rows=con.execute("""SELECT s.source_id,s.sha256,s.relative_path FROM sources s WHERE s.workspace_id=?
        AND length(s.sha256)=64 AND s.sha256 NOT GLOB '*[^0-9A-Fa-f]*'
        AND EXISTS(SELECT 1 FROM sources other WHERE other.workspace_id=s.workspace_id AND other.sha256=s.sha256 COLLATE NOCASE
                   AND other.source_id<>s.source_id)"""+scope,args)
    file_sources=defaultdict(set)
    for sid,digest,path in rows:
        ext=path.rpartition('.')[2].lower()
        if ext in FORMATS:file_sources[(digest.lower(),ext)].add(sid)
    families={sid:key for key,sids in file_sources.items() if len(sids)>1 for sid in sids}
    if not families:return {},{}
    cutoff=" AND julianday(at)<julianday(?,'+1 day')" if as_of else ''
    docs={};events=[]
    for sid in families:
        for row in con.execute("""SELECT letter_id FROM letters WHERE workspace_id=? AND source_id=?
                UNION SELECT id FROM wb_tombstones WHERE workspace_id=? AND kind='letter' AND owner=?""",
                               (workspace,sid,workspace,sid)):
            docs[row[0]]=(sid,set())
    logs=[]
    keys=list(docs)
    for pos in range(0,len(keys),400):
        batch=keys[pos:pos+400];args=[workspace,*batch]+([as_of+'T00:00:00+08:00'] if as_of else [])
        marks=','.join('?' for _ in batch)
        logs.extend(con.execute("""SELECT id,action,entity_id,at,before_json,after_json FROM wb_audits WHERE workspace_id=?
            AND actor='admin' AND action IN ('create','save','addAccount','editAccount','deleteAccount','delete')
            AND coalesce(json_extract(after_json,'$.letterId'),json_extract(before_json,'$.letterId')) IN ("""+marks+")"+cutoff,args))
    logs.sort(key=lambda r:r['id'])
    for row in logs:
        before=json.loads(row['before_json'] or 'null');after=json.loads(row['after_json'] or 'null')
        doc=after or before
        if not isinstance(doc,dict) or doc.get('sourceId') not in families or not doc.get('letterId'):continue
        docs[doc['letterId']]=(doc['sourceId'],{s['segmentId'] for s in doc.get('segments',[])})
        events.append((row,before,after))
    if not events:return {},{}
    raw={}
    for sid in families:
        saved=con.execute("SELECT coalesce(json_extract(draft,'$.auditRecognition.groups'),json_extract(draft,'$.groups')) FROM wb_drafts WHERE workspace_id=? AND source_id=?",(workspace,sid)).fetchone()
        raw[sid]=json.loads(saved[0] or '[]') if saved else []
        for row in con.execute('SELECT letter_id FROM letters WHERE workspace_id=? AND source_id=?',(workspace,sid)):
            ident=row[0]
            if not docs[ident][1]:
                segment_ids={r[0] for r in con.execute('SELECT segment_id FROM segments WHERE letter_id=?',(ident,))}
                docs[ident]=(sid,segment_ids)
    count=Counter(sid for sid,_ in docs.values())
    single={key:all(max(count[sid],len(raw[sid]))<=1 for sid in sids) for key,sids in file_sources.items() if len(sids)>1}
    groups={};original_accounts={}
    for sid,originals in raw.items():
        signatures=[WorkbenchStore._semantic(g) for g in originals]
        frequency=Counter(signatures);key=families[sid]
        groups[sid]=[];original_accounts[sid]={}
        for index,(g,signature) in enumerate(zip(originals,signatures)):
            # Even semantically identical groups remain separate unless they
            # have an unambiguous correspondence across receipts.
            lane=signature if frequency[signature]==1 else (sid,index)
            if single[key]:lane='single'
            segments={s['segmentId']:n for n,s in enumerate(g.get('segments',[]))}
            groups[sid].append((g.get('groupId'),lane,segments))
            accounts=g.get('accounts',[])
            identities=[WorkbenchStore._account_identity(a) for a in accounts];freq=Counter(identities)
            for a,identity in zip(accounts,identities):
                if a.get('bankAccount') and freq[identity]==1:
                    original_accounts[sid][a['accountId']]=(lane,identity)
    bindings={}
    for ident,(sid,segment_ids) in docs.items():
        key=families[sid]
        # A moved account still carries its original ID; it cannot identify
        # the destination group. Use group and segment IDs as evidence instead.
        matches=[g for g in groups[sid] if g[0]==ident]
        if not matches:
            matches=[g for g in groups[sid] if segment_ids.intersection(g[2])]
        lane='single' if single[key] else ident
        skeys={}
        if len(matches)==1:lane,skeys=matches[0][1:]
        bindings[ident]=(key+(lane,),original_accounts[sid],skeys)
    def empty_state():
        return {'accounts':{},'deleted':set(),'moved_out':set(),'placements':set(),'proof':{},'fields':{},'terms':None,'bank':None,'removed':False}
    states=defaultdict(empty_state)
    destinations={}
    # A group deletion applies to receipts already in the same logical file.
    # The next upload begins a fresh round only once its last group was deleted.
    deleted_files={families[before['sourceId']] for row,before,_ in events if row['action']=='delete' and before}
    related=defaultdict(list)
    for ident,(sid,_) in docs.items():
        if families[sid] in deleted_files:related[families[sid]].append(ident)
    received,created,members=_receipt_timeline(con,workspace,
        {sid for sid,key in families.items() if key in deleted_files},
        {lid for lids in related.values() for lid in lids})
    closed=defaultdict(list)

    def round_binding(ident):
        group,akeys,skeys=bindings[ident];file=group[:-1]
        arrival=received.get(docs[ident][0],0)
        generation=next((seq for seq in reversed(closed[file]) if arrival>seq),0)
        return file+(generation,group[-1]),akeys,skeys

    def has_live_peer(file,round_id,when):
        for peer in related[file]:
            sid=docs[peer][0]
            # Migrated rows may predate the upload/create audit log.
            if max(received.get(sid,0),created.get(peer,0))>when:continue
            group,akeys,_=round_binding(peer)
            if group[-2]!=round_id:continue
            status=states.get(group,{})
            accounts=members.get(peer,[])
            moved=status.get('moved_out')
            if not status.get('removed') and not (accounts and moved and all(akeys.get(a) in moved for a in accounts)):
                return True
        return False

    for row,before,after in events:
        doc=after or before; ident=doc['letterId']; family,akeys,skeys=round_binding(ident)
        state=states[family]
        action=row['action'];target=row['entity_id']
        if action=='delete':
            if target==ident:
                state['removed']=True
                file=family[:-2]
                if family[-2]==(closed[file][-1] if closed[file] else 0) and not has_live_peer(file,family[-2],row['id']):
                    closed[file].append(row['id'])
            continue
        if families[doc['sourceId']] in deleted_files:
            members[ident]=[a['accountId'] for a in doc.get('accounts',[])]
        if action=='deleteAccount':
            state['deleted'].add(akeys.get(target,target))
            continue
        if action in ('create','save') and ident!=target:continue
        if action=='create':
            # The draft editor groups all accounts in one transaction. Replay
            # that explicit placement across future byte-identical uploads.
            for account in after['accounts']:
                key=akeys.get(account['accountId'])
                if key and key[0]!=family[-1]:
                    home=family[:-1]+(key[0],)
                    prior=destinations.get((home,key),home)
                    states[prior]['moved_out'].add(key)
                    states[prior]['placements'].discard(key)
                    state['moved_out'].discard(key)
                    state['placements'].add(key)
                    destinations[home,key]=family
            if not before:
                before=_recognition_before_create({'groups':raw[doc['sourceId']]},after)
        declared=after.get('operatorChangedAccounts')
        if not isinstance(declared,list):
            confirmed=doc.get('reviewStatus')=='VERIFIED' and (action=='create' or (before and before.get('reviewStatus')=='PENDING'))
            declared=_manual_changes(before,after,confirmed=confirmed,opening_ids=() if action=='create' else None)
        if not declared:continue
        state.setdefault('audits',{})[row['id']]=dict(audit=row['id'],source=doc['sourceId'],document=ident,
                                                       stamp=row['at'],version=doc['version'])
        before=before or {};prior={a['accountId']:a for a in before.get('accounts',[])}
        if action in ('create','save'):
            if before.get('bank')!=after['bank']:state['bank']=after['bank'];state['bank_audit']=row['id']
            if _business_terms(before)!=_business_terms(after):
                state['terms']=(ident,[(skeys.get(s['segmentId'],s['segmentId']),s) for s in after['segments']])
                state['term_audit']=row['id']
        for a in after.get('accounts',[]):
            aid=a['accountId']
            if aid not in declared or (action in ('addAccount','editAccount') and target!=aid):continue
            key=akeys.get(aid,aid)
            if action=='addAccount':state['deleted'].discard(key)
            fields=state['accounts'].setdefault(key,{})
            owners=state['fields'].setdefault(key,{})
            was=prior.get(aid,{})
            for field in ACCOUNT_FIELDS:
                if (a.get(field) or '')!=(was.get(field) or ''):fields[field]=a.get(field);owners[field]=row['id']
            state['proof'][key]=dict(source=doc['sourceId'],document=ident,account=a,bank=doc['bank'],
                terms=tuple((s['segmentId'],s['effectiveDate'],s['annualRatePct'],s.get('endDateExclusive')) for s in doc['segments']),
                audit=row['id'],stamp=row['at'],version=doc['version'])
    scoped={}
    for ident in bindings:
        scoped[ident]=round_binding(ident)
        family=scoped[ident][0];file=family[:-2]
        if closed[file] and family[-2]!=closed[file][-1]:
            states[family]['removed']=True
    return scoped,states


def resolve(bindings,states,lid,bank,accounts,segments):
    """The chosen carrier's real account IDs stay writable. New schedule rows get durable, carrier-local IDs."""
    if lid not in bindings:return bank,accounts,segments,{},False
    family,akeys,skeys=bindings[lid];state=states.get(family)
    if not state:return bank,accounts,segments,{},False
    proofs={};aa=[]
    moved=state['moved_out']
    removed=state['removed'] or bool(accounts and moved and all(akeys.get(a['accountId']) in moved for a in accounts))
    if not removed:
        for a in accounts:
            aid=a['accountId']; key=akeys.get(aid,aid)
            if key in state['deleted'] or key in moved:continue
            aa.append(dict(a,**state['accounts'].get(key,{})))
            if key in state['proof']:
                proof=state['proof'][key]
                owners=dict(state['fields'].get(key,{}))
                if state.get('bank_audit'):owners['bank']=state['bank_audit']
                if state.get('term_audit'):owners['terms']=state['term_audit']
                ids=sorted({proof['audit'],*owners.values()})
                proofs[aid]=dict(proof,contributing_audits=ids,field_audits=owners,
                                 primary_audit=state['audits'][ids[-1]])
    terms=state['terms']
    if terms:
        origin,values=terms;local={key:ident for ident,key in skeys.items()};segments=[]
        for key,term in values:
            sid=term['segmentId'] if origin==lid else local.get(key)
            if sid is None:sid=uuid5(UUID('3be4dc36-fded-4a66-a240-a911dee2c1bd'),lid+'/'+str(key)).hex
            segments.append(dict(term,segmentId=sid))
    return state['bank'] or bank,aa,segments,proofs,removed


def invalidate_peers(store,con,lid):
    bindings,states=load(con,store.workspace,lid=lid)
    if lid not in bindings:return set()
    family=bindings[lid][0]
    peers=set()
    for other,(key,_,_) in bindings.items():
        if other==lid or key!=family:continue
        # If another tab is editing a different receipt for this original, its
        # next write must reload the changed logical file instead of overwriting it.
        if con.execute('UPDATE letters SET version=version+1 WHERE workspace_id=? AND letter_id=?',(store.workspace,other)).rowcount:
            peers.add(other)
    return peers
