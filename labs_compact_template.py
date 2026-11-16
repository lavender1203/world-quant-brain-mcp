"""Self-contained Labs cell template. CONFIG is inserted by the local emitter."""
print('执行中。。',flush=True)
import json
from pathlib import Path
import numpy as np
import pandas as pd
from brain import Brain
from itertools import combinations

# __CONFIG__

assert 1<=len(CONFIG['fields'])<=5 and len(set(CONFIG['fields']))==len(CONFIG['fields']),'one page supports 1..5 distinct fields'
assert not CONFIG.get('count_breadth',False) or len(CONFIG['fields'])==2,'breadth requires two comparable count fields'

# Validate sourced claims before requesting any data.
economic_keys=['definition','unit','value_kind','entity_and_aggregation','zero_meaning','missing_meaning','denominator_and_sign']
time_keys=['aggregation_period','index_time_meaning','event_time','publication_time','available_time_and_lag','revision_policy','model_vintage','point_in_time','fastexpr_equivalence']
def semantic_claim(value):
    if value is None:return {'value':None,'source':None,'evidence_kind':None,'status':'unresolved'}
    if not isinstance(value,dict):raise ValueError('Semantic claims require value/source/evidence_kind objects')
    supplied=value.get('value');source=value.get('source');kind=value.get('evidence_kind')
    if supplied is not None and (not isinstance(source,str) or not source.strip() or kind not in ['official_metadata','official_documentation','user_hypothesis']):
        raise ValueError('Non-null semantic claims require a source and supported evidence_kind')
    return {'value':supplied,'source':source,'evidence_kind':kind,'status':'unresolved' if supplied is None else 'hypothesis' if kind=='user_hypothesis' else 'documented','meaning':'Source claim only; not independently verified by this panel.'}
semantic_input=CONFIG.get('semantics',{})
assert isinstance(semantic_input,dict) and isinstance(semantic_input.get('fields',{}),dict),'semantics requires a fields mapping'
assert not set(semantic_input.get('fields',{}))-set(CONFIG['fields']),'semantics contains fields outside this batch'
normalized_semantics={}
for fid in CONFIG['fields']:
    supplied=semantic_input.get('fields',{}).get(fid,{})
    assert isinstance(supplied,dict) and not set(supplied)-{'economic','time'},'invalid field semantic groups'
    normalized_semantics[fid]={}
    for group,keys in [('economic',economic_keys),('time',time_keys)]:
        claims=supplied.get(group,{})
        assert isinstance(claims,dict) and not set(claims)-set(keys),'unknown semantic key'
        normalized_semantics[fid][group]={key:semantic_claim(claims.get(key)) for key in keys}

def stats(v):
    v=np.asarray(v,dtype=float);v=v[np.isfinite(v)]
    return None if not v.size else np.quantile(v,[0,.01,.25,.5,.75,.99,1]).tolist()+[float(v.mean())]

def corr(x,y):
    return float(np.corrcoef(x,y)[0,1]) if len(x)>1 and np.std(x)>0 and np.std(y)>0 else None

def numbers(row):
    return ' '.join('NA' if x is None or not np.isfinite(x) else str(int(x)) if float(x).is_integer() else format(x,'.5g') for x in row)

def small(v):
    v=np.asarray(v,dtype=float);v=v[np.isfinite(v)]
    return [None]*3 if not v.size else np.quantile(v,[0,.5,1]).tolist()

def gap_days(events):
    days=first.index.to_numpy(dtype='datetime64[D]').astype('int64');g=[]
    for j in range(events.shape[1]):
        ix=np.flatnonzero(events[:,j]);g.extend(np.diff(days[ix]).tolist())
    return [None,None,None] if not g else [*np.quantile(g,[.5,.95]).tolist(),float(np.mean(g))]

def runs(a,valid,sign=False):
    lengths=[];left=right=0
    for j in range(a.shape[1]):
        ix=np.flatnonzero(valid[:,j]&(a[:,j]!=0) if sign else valid[:,j])
        if not ix.size:continue
        val=np.sign(a[ix,j]) if sign else a[ix,j]
        cuts=np.r_[0,np.flatnonzero((np.diff(ix)!=1)|(val[1:]!=val[:-1]))+1,len(ix)]
        lengths.extend(np.diff(cuts).tolist());left+=int(ix[0]==0);right+=int(ix[-1]==len(a)-1)
    return {'summary':[None,None,None,0] if not lengths else [*np.quantile(lengths,[.5,.95,1]).tolist(),len(lengths)],'left_censored':left,'right_censored':right}

def mean_axis_corr(b,s,q,axis):
    n=q.sum(axis=axis,keepdims=True);safe=np.maximum(n,1)
    x=np.where(q,b,0);y=np.where(q,s,0)
    x=np.where(q,x-x.sum(axis=axis,keepdims=True)/safe,0);y=np.where(q,y-y.sum(axis=axis,keepdims=True)/safe,0)
    xx=(x*x).sum(axis=axis);yy=(y*y).sum(axis=axis);den=np.sqrt(xx*yy)
    ok=(n.squeeze(axis)>1)&(den>0);v=np.divide((x*y).sum(axis=axis),den,out=np.zeros_like(den),where=ok)
    return float(v[ok].mean()) if ok.any() else None

def sample(a,event):
    if not event.any():return None
    rr,cc=np.nonzero(event);k=int(np.argmax(np.abs(a[rr,cc])));i,j=int(rr[k]),int(cc[k])
    return {'date':int(first.index[i].strftime('%Y%m%d')),'column':j,'instrument':str(first.columns[j]),'values':[float(a[z,j]) if np.isfinite(a[z,j]) else None for z in range(max(0,i-1),min(len(a),i+2))],'membership':[int(pool[z,j]) for z in range(max(0,i-1),min(len(a),i+2))]}

brain=Brain(region=CONFIG['region'],universe=CONFIG['universe'],delay=CONFIG['delay'])
scope={k:getattr(brain,k,None) for k in ['region','universe','delay']}
assert scope=={k:CONFIG[k] for k in scope},'SDK scope mismatch'
dates=[]
if CONFIG['start']:dates.append(('>=',CONFIG['start']))
if CONFIG['end']:dates.append(('<=',CONFIG['end']))
kwargs=dict(region=CONFIG['region'],universe=CONFIG['universe'],delay=CONFIG['delay'],raw=False)
if dates:kwargs['dates']=dates
frames={f:brain.get_data_frame(f,**kwargs) for f in CONFIG['fields']}
first=next(iter(frames.values()))
assert first.index.is_unique and first.columns.is_unique and first.index.is_monotonic_increasing
assert len(first)>0,'no dated observations'
if CONFIG['start']:assert first.index.min()>=pd.Timestamp(CONFIG['start']),'loaded date before requested start'
if CONFIG['end']:assert first.index.max()<=pd.Timestamp(CONFIG['end']),'loaded date after requested end'
assert all(x.index.equals(first.index) and x.columns.equals(first.columns) for x in frames.values()),'field alignment mismatch'
mask_error=None
try:
    mk=dict(kwargs);mk['delay']=0
    mask=brain.get_data_frame(CONFIG['mask'],**mk)
    assert mask.index.equals(first.index) and mask.columns.equals(first.columns),'mask alignment mismatch'
    mv=mask.to_numpy(dtype=float)
    assert np.isfinite(mv).all() and np.isin(mv,[0,1]).all(),'mask must be binary'
    pool=mv==1;mask_verified=True
except AssertionError:
    raise
except Exception as exc:
    mask_error=type(exc).__name__;mask_verified=False;pool=np.ones(first.shape,dtype=bool)

out={'scope':scope,'dataset':CONFIG['dataset'],'fields':{},'shape':list(first.shape),'period':[str(first.index.min().date()),str(first.index.max().date())],'mask_verified':mask_verified,'mask_error':mask_error,'denominator':'dated members' if mask_verified else 'all loaded columns; universe membership unverified','pair':None,'rows':[]}
def row(label,values):out['rows'].append([label,values])
row('S',[*first.shape,int(first.index.min().strftime('%Y%m%d')),int(first.index.max().strftime('%Y%m%d')),int(mask_verified),int(pool.sum()),int(pool.any(axis=0).sum())])
row('M',stats(pool.sum(axis=1)))
arrays=[]
for i,(f,x) in enumerate(frames.items(),1):
    a=x.apply(pd.to_numeric,errors='coerce').to_numpy(dtype=float)
    loss=int((x.notna().to_numpy()&np.isnan(a)).sum());assert loss==0,'numeric conversion loss'
    fin=np.isfinite(a);sel=fin&pool;v=a[sel];adj=sel[1:]&sel[:-1];changed=adj&(a[1:]!=a[:-1])
    counts=[int(sel.sum()),int((pool&np.isnan(a)).sum()),int((pool&(a==0)).sum()),int((sel&(a<0)).sum()),int((pool&np.isinf(a)).sum()),int((v!=np.floor(v)).sum()),loss]
    m={'dtype':x.dtypes.astype(str).unique().tolist(),'counts':counts,'full_ratios':[float(fin.mean()),float(np.isnan(a).mean()),float((a==0).mean()),float((fin&(a!=0)).mean())],'distribution':stats(v),'daily_finite':stats(sel.sum(axis=1)),'instrument_finite':stats(sel.sum(axis=0)[pool.any(axis=0)]),'changed_fraction':float(changed.sum()/adj.sum()) if adj.sum() else None,'skew':float(pd.Series(v).skew()) if len(v)>2 and np.std(v)>0 else None,'kurtosis':float(pd.Series(v).kurt()) if len(v)>3 and np.std(v)>0 else None}
    events=np.vstack([np.zeros((1,a.shape[1]),dtype=bool),changed]);m['change_gap_calendar_days']=gap_days(events);m['nonzero_gap_calendar_days']=gap_days(sel&(a!=0))
    m['value_runs']=runs(a,sel);m['sign_runs']=runs(a,sel,True)
    n=pd.DataFrame(sel.astype(int)).rolling(61,min_periods=1).sum().to_numpy();elig=pool&(n>=48);span=np.arange(len(first))[:,None]>=60;full=elig&span&(n==61)
    m['window61']=[int(elig.sum()),int(full.sum()),int((elig&~full).sum()),int((elig&~sel).sum()),int((elig&~span).sum())]
    m['lags']=[]
    for lag in [1,2,5,20]:
        q=sel[lag:]&sel[:-lag];m['lags'].append([int(q.sum()),corr(a[:-lag][q],a[lag:][q])])
    m['sentinel_values']=[-9999,-999,-99,-1,99,999]
    m['sentinel_counts']=[int((pool&(a==z)).sum()) for z in m['sentinel_values']]
    m['nonzero_distribution']=stats(v[v!=0]);m['daily_zero']=small((pool&(a==0)).sum(axis=1))
    m['unique_finite_count']=int(np.unique(v).size)
    m['annual_coverage']=[]
    for year in sorted(set(first.index.year)):
        ix=first.index.year==year;total=int(pool[ix].sum());finite=int(sel[ix].sum())
        m['annual_coverage'].append([int(year),finite,total,finite/total if total else None])
    yr=[x for x in m['annual_coverage'] if x[3] is not None]
    m['annual_extremes']=[None]*4 if not yr else [min(x[3] for x in yr),max(x[3] for x in yr),min(yr,key=lambda x:x[3])[0],max(yr,key=lambda x:x[3])[0]]
    m['constant_instruments_48']=sum(int(np.unique(a[:,j][sel[:,j]]).size==1) for j in np.flatnonzero(sel.sum(axis=0)>=48))
    if v.size:
        q1,q3=np.quantile(v,[.25,.75]);lo,hi=q1-1.5*(q3-q1),q3+1.5*(q3-q1)
        m['iqr_tail_counts']=[int((v<lo).sum()),int((v>hi).sum())];m['winsor_p01_p99_distribution']=stats(np.clip(v,*np.quantile(v,[.01,.99])))
    else:m['iqr_tail_counts']=[0,0];m['winsor_p01_p99_distribution']=None
    jump=np.where(events,np.abs(a-np.vstack([a[:1],a[:-1]])),0);rr,cc=np.unravel_index(np.argmax(jump),a.shape)
    m['largest_jump_sample']=sample(a,np.eye(1,len(a),rr,dtype=bool).T&np.eye(1,a.shape[1],cc,dtype=bool)) if events.any() else None
    m['zero_sample']=sample(a,sel&(a==0));m['missing_sample']=sample(a,pool&np.isnan(a))
    out['fields'][f]=m;arrays.append(a)
    row(f'F{i}',counts);row(f'R{i}',m['full_ratios']);row(f'Q{i}',m['distribution']);row(f'D{i}',m['daily_finite']);row(f'I{i}',m['instrument_finite']);row(f'U{i}',[m['changed_fraction'],m['skew'],m['kurtosis']])
if len(arrays)==2 and not CONFIG.get('count_breadth',False):
    b,s=arrays;common=pool&np.isfinite(b)&np.isfinite(s)
    out['pair']={'common':int(common.sum()),'pooled_corr':corr(b[common],s[common])}
    row('C',[out['pair']['common'],out['pair']['pooled_corr']])
if len(arrays)==2 and CONFIG.get('count_breadth',False):
    b,s=arrays;common=pool&np.isfinite(b)&np.isfinite(s);ok=common&(b>=0)&(s>=0)&((b+s)>0)
    breadth=np.full(b.shape,np.nan);np.divide(b-s,b+s,out=breadth,where=ok)
    pair={'common':int(common.sum()),'bothzero':int((common&(b==0)&(s==0)).sum()),'valid_breadth':int(ok.sum()),'pooled_corr':corr(b[common],s[common]),'breadth_distribution':stats(breadth[ok]),'lags':[]}
    row('P',[pair['common'],pair['bothzero'],pair['valid_breadth'],pair['pooled_corr']]);row('B',pair['breadth_distribution'])
    for lag in [1,2,5,20]:
        q=ok[lag:]&ok[:-lag];x=breadth[:-lag][q];y=breadth[lag:][q];nz=(x!=0)&(y!=0)
        values=[lag,int(q.sum()),corr(x,y),float((np.sign(x[nz])==np.sign(y[nz])).mean()) if nz.any() else None]
        pair['lags'].append(values);row('L',values)
    n=pd.DataFrame(ok.astype(int)).rolling(61,min_periods=1).sum().to_numpy();eligible=pool&(n>=48);span=np.arange(len(first))[:,None]>=60;complete=eligible&span&(n==61)
    pair['window61']=[int(eligible.sum()),int(complete.sum()),int((eligible&~complete).sum()),int((eligible&ok).sum()),int((eligible&~ok).sum()),int((eligible&~span).sum())];row('W',pair['window61']);out['pair']=pair
out['pair_correlations']=[]
for i,j in combinations(range(len(arrays)),2):
    b,s=arrays[i],arrays[j];q=pool&np.isfinite(b)&np.isfinite(s)
    out['pair_correlations'].append({'fields':[i+1,j+1],'common':int(q.sum()),'pooled':corr(b[q],s[q]),'mean_by_date':mean_axis_corr(b,s,q,1),'mean_by_instrument':mean_axis_corr(b,s,q,0)})

def cell(v):
    if isinstance(v,(list,tuple)):return '/'.join(cell(x) for x in v)
    if v is None or not np.isfinite(v):return 'NA'
    return str(int(v)) if float(v).is_integer() else format(v,'.4g').replace('e+0','e').replace('e-0','e-').replace('e+','e')

def quant(m,key,ix):return [m[key][i] if m[key] else None for i in ix]
columns=list(out['fields'].values());lines=[' '.join([CONFIG['dataset'],scope['region'],scope['universe'],'D'+str(scope['delay'])])]
mapping=[f'{i} {f} '+','.join(out['fields'][f]['dtype']) for i,f in enumerate(frames,1)]
for i in range(0,len(mapping),2):lines.append(' | '.join(mapping[i:i+2]))
lines+=['S '+numbers(out['rows'][0][1])+' | rows cols start end mask cells instruments',
        'M '+numbers(small(pool.sum(axis=1)))+' | members min/median/max; mask0=full columns unverified',
        'Columns=field IDs; /=tuple; NA=unknown; AC=n/rho; runs=median/p95/max/n (boundary censored)',
        'Cij common/pooled/meanXS/meanTS; X field date/col:prev/current/next:membership; Z0/NA date/col']
table=[('N fin/nan/0/neg',lambda m:m['counts'][:4]),('E inf/nonint/loss',lambda m:m['counts'][4:]),('R full fin/nan/0/nz',lambda m:m['full_ratios']),
       ('Q min/p01/p25',lambda m:quant(m,'distribution',[0,1,2])),('Q p50/p75/p99/max',lambda m:quant(m,'distribution',[3,4,5,6])),('Mean/nz50/nz99',lambda m:[*quant(m,'distribution',[7]),*quant(m,'nonzero_distribution',[3,5])]),
       ('Sk/Kurt/uniq/const48',lambda m:[m['skew'],m['kurtosis'],m['unique_finite_count'],m['constant_instruments_48']]),('Daily fin min/md/max',lambda m:quant(m,'daily_finite',[0,3,6])),('Inst fin min/md/max',lambda m:quant(m,'instrument_finite',[0,3,6])),('Daily0 min/md/max',lambda m:m['daily_zero']),
       ('Chg/gapD50/95/mean',lambda m:[m['changed_fraction'],*m['change_gap_calendar_days']]),('NZ gapD50/95/mean',lambda m:m['nonzero_gap_calendar_days']),('Sent -9999/-999/-99/-1',lambda m:m['sentinel_counts'][:4]),('Sent99/999',lambda m:m['sentinel_counts'][4:]),
       ('IQRtail lo/hi',lambda m:m['iqr_tail_counts']),('Wins p25/p50/p75',lambda m:quant(m,'winsor_p01_p99_distribution',[2,3,4])),('W61 elig/full/badNow',lambda m:[m['window61'][i] for i in [0,1,3]]),('W61 partial/cold',lambda m:[m['window61'][i] for i in [2,4]]),('Year min/max/loYr/hiYr',lambda m:m['annual_extremes'])]
for k in range(4):table.append(('AC'+str([1,2,5,20][k]),lambda m,k=k:m['lags'][k]))
table += [('Value runs',lambda m:m['value_runs']['summary']),('Sign runs',lambda m:m['sign_runs']['summary']),('Censor valL/R sigL/R',lambda m:[m['value_runs']['left_censored'],m['value_runs']['right_censored'],m['sign_runs']['left_censored'],m['sign_runs']['right_censored']]),
          ('Z0 date/col',lambda m:[m['zero_sample']['date'],m['zero_sample']['column']] if m['zero_sample'] else [None,None]),('NA date/col',lambda m:[m['missing_sample']['date'],m['missing_sample']['column']] if m['missing_sample'] else [None,None])]
rendered=[[label,*[cell(fn(m)) for m in columns]] for label,fn in table]
widths=[max(len(row[k]) for row in rendered+[['metric',*[str(i+1) for i in range(len(columns))]]]) for k in range(len(columns)+1)]
lines.append(' '.join(x.rjust(w) for x,w in zip(['metric',*[str(i+1) for i in range(len(columns))]],widths)))
lines += [' '.join(x.rjust(w) for x,w in zip(row,widths)) for row in rendered]
pair_lines=['C'+''.join(map(str,p['fields']))+' '+cell([p[k] for k in ['common','pooled','mean_by_date','mean_by_instrument']]) for p in out['pair_correlations']]
for i in range(0,len(pair_lines),2):lines.append(' | '.join(pair_lines[i:i+2]))
for i,m in enumerate(columns,1):
    x=m['largest_jump_sample'];lines.append('X '+str(i)+' '+(cell([x['date'],x['column']])+':'+cell(x['values'])+':'+cell(x['membership']) if x else 'NA'))
if CONFIG.get('count_breadth',False):
    p=out['pair'];lines.append('B common/00/valid/rho '+cell([p['common'],p['bothzero'],p['valid_breadth'],p['pooled_corr']]))
    lines.append('B min/md/max '+cell([p['breadth_distribution'][i] for i in [0,3,6]]) if p['breadth_distribution'] else 'B min/md/max NA')
    lines.append('B AC1/2/5/20 '+cell([x[2] for x in p['lags']]))
    lines.append('B W elig/full/partial/nowOK/nowBad/cold '+cell(p['window61']))
# Definitions are sourced claims, never inferred from names or panel statistics.
semantic_fields={};tokens=[]
for i,(fid,a) in enumerate(zip(frames,arrays),1):
    econ=normalized_semantics[fid]['economic'];timing=normalized_semantics[fid]['time']
    q=pool&np.isfinite(a);v=a[q];kind=econ['value_kind'];conflicts=[]
    if kind['status']=='documented':
        domain=kind['value'];bad=None
        if domain=='log_probability':bad=v>0
        elif domain=='probability':bad=(v<0)|(v>1)
        elif domain=='nonnegative_count':bad=(v<0)|(v!=np.floor(v))
        if bad is not None:
            audit={'declared_domain':domain,'finite_denominator':len(v),'violations':int(bad.sum()),'scope_denominator':out['denominator'],'representation':'raw=False','claim_source':kind['source']}
            if bad.any():conflicts.append(audit)
        else:audit=None
    else:audit=None
    semantic_fields[fid]={'economic':econ,'time':timing,'domain_audit':audit,'conflicts':conflicts,'observed_clock':{'loaded_index_period':out['period'],'index_calendar_gap_min_median_max':small(np.diff(first.index.to_numpy(dtype='datetime64[D]').astype('int64'))),'configured_delay':CONFIG['delay'],'representation':'raw=False','dated_membership_verified':mask_verified,'changed_fraction':out['fields'][fid]['changed_fraction'],'change_gap_calendar_days':out['fields'][fid]['change_gap_calendar_days'],'window61_validity':('finite value AND historical membership' if mask_verified else 'finite value in loaded columns; membership unknown')+'; row window; beginning is censored'},'not_established_by_observations':['publication/availability timestamp','absence of revisions/look-ahead','source aggregation period','FastExpr value/operator equivalence','economic causality']}
    tokens.append(str(i)+':'+str(sum(c['status']=='documented' for c in econ.values()))+'/'+str(sum(c['status']=='documented' for c in timing.values()))+'/'+('NA' if audit is None else str(audit['violations'])))
out['economic_time_semantics']={'schema_version':1,'fields':semantic_fields,'rule':'Unknown remains null. Documented means source says it; observed changes and configured Delay do not prove publication time or PIT.'}
# Reserve two page rows; their underlying statistics remain in the full JSON.
drop_labels=['Sign runs','Censor valL/R sigL/R']
lines=[line for line in lines if not any(line.lstrip().startswith(label+' ') for label in drop_labels)]
lines.append('SEM field:documentedEconomic/documentedTime/domainViolations '+ ' | '.join(tokens))
lines.append('TIME index/gaps/changes=observations; Delay=configuration; release/PIT/FastExpr equivalence need separate evidence')
assert len(lines)<=48,'page budget; shorten supplemental output, not semantic evidence'
out['screen_lines']=lines;out['screen_size']={'lines':len(lines),'columns':max(map(len,lines))}
Path(CONFIG['output']).write_text(json.dumps(out,allow_nan=False,separators=(',',':')),encoding='utf-8')
print('\n'.join(lines),flush=True)
print('执行完成',flush=True)
