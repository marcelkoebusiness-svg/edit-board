#!/usr/bin/env python3
"""Airlearn editor. Commands (run in a work folder):
  scripts FILE.pdf...            parse script PDFs -> scripts.json
  draft RAW.mp4... [--lang vi] [--full]   listen to raw clips, match them to a script -> plans/airNNN.json + review table
  match RAW.mp4...               only show which clip is which air code (hook on screen + voice)
  build [airNNN...]              render plans -> out/airNNN.mp4
  check [airNNN...]              verify renders, prints problems only; check_*.jpg shows the first clip and any with problems (--full: all)
"""
import sys,os,re,json,glob,subprocess,difflib
import numpy as np
HERE=os.path.dirname(os.path.abspath(__file__)); ASSETS=next(p for p in (os.path.join(HERE,'assets'),os.path.join(HERE,'..','assets')) if os.path.isdir(p))
sys.path.insert(0,HERE); import fit
FULL=False
MODELS=os.environ.get('AIRLEARN_MODELS',os.path.expanduser('~/airlearn_models'))
W,H,FPS=1080,1920,60
STYLE=dict(size=90,sub_size=54,y=.805,sub_y=.842,stroke=6,sub_stroke=4,lead=.06,tail=.07,max_words=3,max_chars=17)
fr=lambda t:int(round(t*FPS))
def cores():
    """the processors this server may really use: in a container the machine can show many more, and too many threads make it crawl"""
    n=len(os.sched_getaffinity(0)) if hasattr(os,'sched_getaffinity') else os.cpu_count() or 2
    try:
        q,p=open('/sys/fs/cgroup/cpu.max').read().split()
        if q!='max': n=min(n,max(1,int(int(q)/int(p))))
    except (OSError,ValueError): pass
    return max(1,min(n,8))
NT=cores()
run=lambda *a:subprocess.run(a,capture_output=True)

# ---------- scripts ----------
LANG=dict(vietnamese='vi',indonesian='id',arabic='ar',japanese='ja',korean='ko',french='fr',spanish='es',german='de',italian='it',chinese='zh',portuguese='pt',russian='ru',turkish='tr',thai='th',hindi='hi',dutch='nl',english='en')
def docx_text(f):
    """the text of a Word / Google Docs file, one line per paragraph or line break"""
    import zipfile; import xml.etree.ElementTree as ET
    ns='{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'; root=ET.fromstring(zipfile.ZipFile(f).read('word/document.xml')); o=[]
    for p in root.iter(ns+'p'):
        o.append(''.join(e.text or '' if e.tag==ns+'t' else '\n' if e.tag in(ns+'br',ns+'cr') else ' ' if e.tag==ns+'tab' else '' for e in p.iter()))
    return '\n'.join(o)
def parse_scripts(files):
    out={}
    for f in files:
        x=os.path.splitext(f)[1].lower()
        out.update(parse_text(docx_text(f) if x=='.docx' else open(f,encoding='utf8').read() if x=='.txt' else run('pdftotext','-layout',f,'-').stdout.decode('utf8','ignore')))
    return out
def parse_text(t):
    out={}
    if True:
        t=re.sub('[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]','',t).replace('\f','\n').replace('\u00a0',' ')
        # a script block starts at a line that is only the code
        idx=[(m.start(),m.group(1)) for m in re.finditer(r'(?m)^\s*#air\s*(\d+)\s*$',t)]
        for (a,c),b in zip(idx,[x[0] for x in idx[1:]]+[len(t)]):
            blk=t[a:b]; d=dict(code='air'+c,hook='',caption='',lines=[],lang=None); cur=None
            for ln in blk.split('\n')[1:]:
                s=ln.strip()
                m=re.match(r'(?i)(AI speech|Creator speech|Text overlay|Persistent Hook|Caption|Script|Inspiration|Expression|AI Voiceover|NOTE|Note|Video Structure|Video Guidelines)\s*:\s*(.*)',s)
                if m:
                    k,v=m.group(1).lower(),m.group(2).strip()
                    if k in('ai speech','creator speech'): d['lines'].append(dict(who='AI' if k[0]=='a' else 'ME',say=v,over='')); cur=('say',)
                    elif k=='text overlay' and d['lines']:
                        if d['lines'][-1]['over']: cur=None     # stray extra overlay
                        else: d['lines'][-1]['over']=v; cur=('over',)
                    elif k=='persistent hook': d['hook']=v; cur=('hook',)
                    elif k=='caption': d['caption']=v; cur=('caption',)
                    else: cur=None
                    if k in('expression','video structure'): break
                elif s and cur:
                    k=cur[0]
                    if k in('say','over'): d['lines'][-1][k]+=' '+s
                    else: d[k]+=' '+s
                elif not s and cur and cur[0]!='caption': cur=None
            m=re.search(r'(?i)#learn(\w+)',d['caption']) ; l=LANG.get(m.group(1).lower()) if m else None
            if not l:
                m=re.search(r'(?i)to (\w+)\s*$|English to (\w+)',blk); l=LANG.get((m.group(1) or m.group(2) or '').lower()) if m else None
            d['lang']=l
            if d['lines']: out[d['code']]=d
    return out

# ---------- media ----------
def dur(f): return float(run('ffprobe','-v','error','-show_entries','stream=duration','-select_streams','v','-of','csv=p=0',f).stdout.decode().split()[0].strip(','))
def gray(f,vf): return np.frombuffer(run('ffmpeg','-v','error','-i',f,'-vf',vf,'-f','rawvideo','-pix_fmt','gray','-').stdout,np.uint8).reshape(-1,96,54).astype(np.float32)
def audio(f,w):
    import soundfile as sf
    run('ffmpeg','-v','error','-y','-i',f,'-vn','-ac','1','-ar','16000',w); return sf.read(w,dtype='float32')[0]
def env(a):
    n=len(a)//160; return 20*np.log10(np.sqrt((a[:n*160].reshape(n,160)**2).mean(1))+1e-6)
def phrases(E,drop=26,gap=.17,tight=True):
    th=np.percentile(E,95)-drop; S=[];s=None;l=0
    for i,v in enumerate(E>th):
        if v:
            if s is None: s=i
            l=i
        elif s is not None and i-l>gap*100: S.append((s/100,(l+1)/100)); s=None
    if s is not None: S.append((s/100,(l+1)/100))
    if tight:                                                    # shave quiet noise off the edges so no dead air is left
        hi=np.percentile(E,95)-21; o=[]
        for b,e in S:
            k=np.where(E[int(b*100):int(e*100)]>hi)[0]
            if len(k):
                x,y=b+k[0]/100,b+(k[-1]+1)/100
                if x-b>.10: b=x-.04
                if e-y>.15: e=y+.08
            o.append((round(b,2),round(e,2)))
        S=o
    return [x for x in S if x[1]-x[0]>.08]
def pts(f):
    x=run('ffprobe','-v','error','-select_streams','v','-show_entries','packet=pts_time','-of','csv=p=0',f).stdout.decode().split()
    t=np.sort(np.array([float(a.strip(',')) for a in x if a.strip(',') not in('','N/A')])); return t[t>=0]
def flips(f):
    """Camera flips: the app records no frames for ~0.3s, then a few dark/unfocused ones. That gap is visible in the
    timestamps, so no decoding is needed. Returns unusable [start,end]."""
    x=pts(f); g=[(round(float(a)-.02,3),round(float(b)+.15,3)) for a,b in zip(x,x[1:]) if .2<b-a<1.6]
    o=[]
    for a,b in g:                                                # two gaps with only a few frames in between are one flip
        if o and a-o[-1][1]<.25: o[-1]=(o[-1][0],b)
        else: o.append((a,b))
    return o or flips_by_picture(f)
def flips_by_picture(f):
    """Backup for clips whose frames were evened out (no timestamp gaps): look for the frozen picture itself. Slower."""
    v=gray(f,'fps=60,scale=54:96'); m=v.mean((1,2)); d=np.r_[9,np.abs(np.diff(v,axis=0)).mean((1,2))]; out=[];s=None
    for i,x in enumerate(np.r_[d<.25,False]):
        if x and s is None: s=i
        if not x and s is not None:
            if 9<=i-s<=75:
                j=min(i+20,len(v)-1)
                if np.abs(v[max(0,s-2)]-v[j]).mean()>18:          # picture really changed: a flip, not a still moment
                    ref=np.median(m[i+24:i+48]) if i+30<len(m) else np.median(m); k=i
                    while k<min(len(m)-1,i+40) and m[k]<.82*ref: k+=1
                    out.append(((s-4)/60,(k+3)/60))
            s=None
    return [(round(a,3),round(b,3)) for a,b in out]

# ---------- listening ----------
_R={}
def parakeet():
    if 'p' not in _R:
        import sherpa_onnx; d=MODELS+'/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8/'
        _R['p']=sherpa_onnx.OfflineRecognizer.from_transducer(encoder=d+'encoder.int8.onnx',decoder=d+'decoder.int8.onnx',joiner=d+'joiner.int8.onnx',tokens=d+'tokens.txt',num_threads=NT,model_type='nemo_transducer')
    return _R['p']
def whisper(lang):
    if _R.get('wl')!=lang:
        import sherpa_onnx,gc; _R.pop('w',None); gc.collect(); d=MODELS+'/sherpa-onnx-whisper-turbo/turbo-'; _R['wl']=lang
        if not os.path.exists(d+'tokens.txt'): print('fetching the extra language model (~70 s, once)',flush=True); subprocess.run(['bash',HERE+'/setup.sh','whisper'],check=True)
        _R['w']=sherpa_onnx.OfflineRecognizer.from_whisper(encoder=d+'encoder.int8.onnx',decoder=d+'decoder.int8.onnx',tokens=d+'tokens.txt',num_threads=NT,language=lang,tail_paddings=300)
    return _R['w']
def hear(r,a):
    s=r.create_stream(); s.accept_waveform(16000,np.r_[np.zeros(1600,'f4'),a,np.zeros(1600,'f4')]); r.decode_stream(s); return s.result
def pk_words(a,b,e):
    R=hear(parakeet(),a[int(max(0,b-.1)*16000):int((e+.1)*16000)]); o=[]
    for t,x in zip(R.tokens,R.timestamps):
        if t.startswith((' ','▁')) or not o: o.append([t.strip(' ▁'),max(b,min(e-.05,x+b-.2))])
        else: o[-1][0]+=t
    return [w for w in o if norm(w[0])]
CJK=lambda s:any(0x3040<=ord(c)<=0x30ff or 0x4e00<=ord(c)<=0x9fff or 0x0e00<=ord(c)<=0x0e7f for c in s)
_k=None
def norm(s,lang=None):
    global _k
    if any(0x3040<=ord(c)<=0x9fff for c in s) and lang!='zh':
        if _k is None:
            import pykakasi; _k=pykakasi.kakasi()
        s=''.join(x['hepburn'] for x in _k.convert(s))
    from unidecode import unidecode
    return re.sub(r'[^a-z0-9]','',unidecode(s).lower())
def split_words(s):
    if CJK(s):
        if not any(0x3040<=ord(c)<=0x30ff or 0x0e00<=ord(c)<=0x0e7f for c in s):      # Chinese
            import warnings; warnings.simplefilter('ignore'); import jieba,logging; jieba.setLogLevel(logging.ERROR); o=[]
            for w in s.split():
                for x in jieba.lcut(w):
                    if o and (not re.sub(r'\W','',x) and x not in '“‘("') : o[-1]+=x
                    elif o and o[-1] in('“','‘','(','"'): o[-1]+=x
                    else: o.append(x)
            return o
        import budoux
        p=budoux.load_default_japanese_parser() if any(0x3040<=ord(c)<=0x30ff for c in s) else (budoux.load_default_thai_parser() if any(0x0e00<=ord(c)<=0x0e7f for c in s) else budoux.load_default_simplified_chinese_parser())
        return [x for w in s.split() for x in p.parse(w)]
    return s.split()
STOP=set('a an the and or but with of to in for my your is y e el la los las un una con de que o le les des et du der die das ein eine und il lo i gli di che per o os um uma'.split())
PK=set('bg hr cs da nl en et fi fr de el hu it lv lt mt pl pt ro sk sl es sv ru uk'.split())   # languages the fast model knows
sim=lambda a,b:difflib.SequenceMatcher(None,a,b,autojunk=False).ratio() if a and b else 0

# ---------- captions from the script ----------
PAIR=re.compile(r'''["'“‘]([^"'“”‘’]*(?:[’'][a-z][^"'“”‘’]*)*)["'”’]\s*\(["“]?([^)"”]+)["”]?\)''')
EMOJI=re.compile('[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\u2B00-\u2BFF]+')      # the caption font has no emoji: they would show as empty boxes
def line_caps(L,lang):
    return [[EMOJI.sub('',t).strip(),(EMOJI.sub('',u).strip() or None) if u else None] for t,u in _line_caps(L,lang) if EMOJI.sub('',t).strip()]
def _line_caps(L,lang):
    """-> list of (text, sub) caption chunks for one script line. Big = what is said, small = the script's English."""
    say=clean_say(L['say']); over=L['over'].strip() or say
    pairs=[(a.strip(' .'),b.strip(' .')) for a,b in PAIR.findall(over)]
    o=[]                                                         # '¿Comí? ¿Comiendo?' ("I ate? Eating?") -> one translation per sentence
    for a,b in pairs:
        x,y=[re.split(r'(?<=[.?!…])\s+',q) for q in (a,b)]; o+=list(zip(x,y)) if len(x)==len(y)>1 else [(a,b)]
    multi=len(o)>len(pairs); pairs=o
    plain=PAIR.sub(lambda m:m.group(1),over)
    foreign=None
    ws,wo=[{norm(x) for x in q.split()}-{''} for q in (say,plain)]
    if not pairs and say and norm(say)!=norm(plain) and (CJK(say) or len(ws&wo)<=.4*len(ws)): foreign=over.strip(' "“”')
    text=say or plain
    if pairs and any(CJK(c) for c in say) and not CJK(plain): text=plain.strip('"“”\' ')   # script wants the romanised word
    words=split_words(text); chunks=[];cur=[]
    lim=STYLE['max_chars']; fits=lambda x:len(' '.join(x))<=(8 if CJK(''.join(x)) else lim)
    def flush():
        nonlocal cur
        if cur: chunks.append(cur); cur=[]
    parts=[];p=[]
    for w in words:
        p.append(w)
        if re.search(r'[.!?…,:;。、！？]["”’]?$',w): parts.append(p); p=[]
    if p: parts.append(p)
    for p in parts:
        n=len(p); k=-(-n//STYLE['max_words'])
        while True:
            sz=[n//k+(1 if i<n%k else 0) for i in range(k)]; it=iter(p); c=[[next(it) for _ in range(z)] for z in sz]
            if k>=n or all(fits(x) for x in c): break
            k+=1
        i=0
        while i<len(c):
            if len(c[i])>1 and norm(c[i][-1]) in STOP and i+1<len(c):
                c[i+1].insert(0,c[i].pop())
                j=i+1
                while j<len(c) and (len(c[j])>STYLE['max_words'] or len(' '.join(c[j]))>lim+2) and len(c[j])>1:
                    if j+1==len(c): c.append([])
                    c[j+1].insert(0,c[j].pop()); j+=1
            i+=1
        chunks+=[x for x in c if x]
    # join very short neighbours ("Correct." + "Next.") when they stay within the limits
    i=0
    while i<len(chunks)-1:
        a,b=chunks[i],chunks[i+1]
        if not multi and len(a)+len(b)<=2 and len(' '.join(a+b))<=lim and not CJK(''.join(a+b)): chunks[i]=a+b; del chunks[i+1]
        else: i+=1
    out=[]; glue='' if CJK(text) else ' '
    spans=[(norm(a,lang),b) for a,b in pairs]; ow={norm(x) for x in plain.split()}
    k=1
    while k<len(chunks):                                         # loose punctuation belongs to the word before it
        if not norm(''.join(chunks[k])): chunks[k-1][-1]+=''.join(chunks[k]); del chunks[k]
        else: k+=1
    full=norm(text,lang); pos=0
    for c in chunks:
        t=c[0]
        for x in c[1:]: t+=('' if glue=='' and (CJK(t[-1]) or CJK(x[0]) or t[-1] in '“‘("') else ' ')+x
        n=norm(t,lang); sub=None
        if foreign: sub=None if not CJK(t) and CJK(text) and all(norm(x) in ow for x in t.split()) else foreign
        else:
            for a,b in spans:
                i=full.find(a)
                if i>=0 and pos>=i-1 and pos+len(n)<=i+len(a)+1 and norm(b)!=n: sub=b
        pos+=len(n); out.append([t,sub])
    groups=[(foreign,text)] if foreign else [(b,a) for a,b in pairs]
    done=False
    for b,a in groups:                                           # a list: give every caption its own part of the translation
        ix=[i for i,c in enumerate(out) if c[1]==b]
        if len(ix)<2: continue
        x,y=[[z for z in re.split(r'(?<=[,،、，])\s*',q) if z.strip()] for q in (a,b)]
        if len(x)<2 or len(y)%len(x): continue
        k_=len(y)//len(x); ends=np.cumsum([len(norm(z,lang)) for z in x]); pos_=0
        for i in ix:
            n_=len(norm(out[i][0],lang)); u,v=int(np.searchsorted(ends,pos_,side='right')),int(np.searchsorted(ends,pos_+n_-.5)); pos_+=n_
            out[i][1]=' '.join(y[min(u,len(x)-1)*k_:(min(v,len(x)-1)+1)*k_]).strip()
        done=True; k_=0
        while k_<len(ix):                                        # still a long sentence: share it out over the captions it covers
            z=k_
            while z+1<len(ix) and out[ix[z+1]][1]==out[ix[k_]][1]: z+=1
            if z>k_ and len(out[ix[k_]][1])>34: spread(out,ix[k_:z+1],out[ix[k_]][1],lang)
            k_=z+1
    if not foreign and not done:
        for b,a in groups:
            ix=[i for i,c in enumerate(out) if c[1]==b]
            if len(ix)>1 and len(b)>32: spread(out,ix,b,lang)
    if foreign and not done and len(foreign)>32: spread(out,[i for i,c in enumerate(out)],foreign,lang)
    return out
def clean_say(t):
    """the words to say, without pronunciation help like *(miànfěn?)* or (Koh-mehr!)"""
    t=re.sub(r'\*\(.*?\)\*','',t); return re.sub(r'\s*\((?=[^)]*[A-Za-z]-[A-Za-z])[A-Za-z\-?!.,\' ]+\)','',t).strip() or t.strip()
def spread(out,ix,foreign,lang):
    if True:                              # long translation: split at commas / connecting words
        w=foreign.split(); pc=[[]]
        for i,x in enumerate(w):
            cur=' '.join(pc[-1])
            brk=pc[-1] and (len(cur)+1+len(x)>32 or (len(cur)>12 and (re.search(r'[,.!?;:…]$',pc[-1][-1]) or x.lower() in('and','but','because','so','or','that'))))
            if brk: pc.append([])
            pc[-1].append(x)
        pc=[' '.join(x) for x in pc]; cl=[len(norm(out[i][0],lang)) for i in ix]; tot=sum(cl) or 1; pl=np.cumsum([len(p) for p in pc])/sum(len(p) for p in pc); acc=0
        for i,z in zip(ix,cl):
            mid=(acc+z/2)/tot; acc+=z
            if out[i][1]: out[i][1]=pc[int(np.searchsorted(pl,mid))]

# ---------- matching script to voice ----------
def align(caps,words,S,lang):
    """caps: [(text,sub,line)], words: [[w,t]] heard. Returns start time + confidence for every caption."""
    T=[(i,norm(w,lang)) for i,c in enumerate(caps) for w in split_words(c[0]) if norm(w,lang)]; A=[(norm(w,lang),t) for w,t in words]
    n,m=len(T),len(A); D=np.zeros((n+1,m+1)); B=np.zeros((n+1,m+1),int); D[:,0]=-.12*np.arange(n+1); D[0]=-.10*np.arange(m+1); B[1:,0]=1; B[0,1:]=2
    SM=np.array([[sim(a[1],b[0]) for b in A] for a in T]) if n and m else np.zeros((n,m))
    for i in range(1,n+1):
        for j in range(1,m+1):
            c=(D[i-1,j-1]+SM[i-1,j-1]-.33, D[i-1,j]-.12, D[i,j-1]-.10); B[i,j]=int(np.argmax(c)); D[i,j]=c[B[i,j]]
    i,j=n,m; hit={}
    while i or j:
        b=B[i,j]
        if b==0: 
            if SM[i-1,j-1]>=.5: hit[i-1]=(j-1,SM[i-1,j-1])
            i-=1;j-=1
        elif b==1: i-=1
        else: j-=1
    # speech-time axis (silence removed) so unheard words are spread over speech only
    def st(t): return sum(min(max(t-a,0),b-a) for a,b in S)
    def inv(x):
        for a,b in S:
            if x<b-a-.04: return a+x
            x-=b-a
        return S[-1][1]-.05
    ln=[max(2,len(t[1])) for t in T]; cum=np.r_[0,np.cumsum(ln)]
    anc=[(0,0.0)]+[(cum[k],st(A[hit[k][0]][1])) for k in sorted(hit)]+[(cum[-1],st(S[-1][1]))]
    anc=sorted({a:b for a,b in anc}.items()); xs=[a for a,_ in anc]; ys=np.maximum.accumulate([b for _,b in anc])
    out=[]
    for ci in range(len(caps)):
        ks=[k for k,t in enumerate(T) if t[0]==ci]
        if not ks: out.append([out[-1][0] if out else S[0][0],0]); continue
        t=inv(float(np.interp(cum[ks[0]],xs,ys))); out.append([t,float(np.mean([hit[k][1] if k in hit else 0 for k in ks]))])
    used={hit[k][0] for k in hit}
    return out,used
def hook_on_screen(f):
    """reads the Snapchat-style bar that is filmed into the clip"""
    try: from rapidocr_onnxruntime import RapidOCR
    except ImportError: return []
    if 'o' not in _R: _R['o']=RapidOCR(intra_op_num_threads=NT,inter_op_num_threads=1)
    out=[]
    for t in (1.5,dur(f)*.5):
        b=run('ffmpeg','-v','error','-ss',f'{t:.2f}','-i',f,'-frames:v','1','-vf','scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:620:0:290','-f','rawvideo','-pix_fmt','bgr24','-').stdout
        if len(b)==1080*620*3:
            L=[x[1] for x in (_R['o'](np.frombuffer(b,np.uint8).reshape(620,1080,3).copy())[0] or [])]; out+=L+[' '.join(L[i:i+2]) for i in range(len(L)-1)]
        if any(len(norm(x))>9 for x in out): break
    return out
def match_clips(raws,scripts,heard):
    """clip -> (code, note). Hook on screen first, what is said second (several scripts can share one hook)."""
    H={c:norm(d['hook'] or d['caption'].split('#')[0]) for c,d in scripts.items()}; T={c:norm(' '.join(clean_say(l['say']) for l in d['lines'])) for c,d in scripts.items()}
    B={c:{w for w in (norm(x) for l in d['lines'] for x in l['say'].split()) if len(w)>2} for c,d in scripts.items()}; sc={}; hk={}; vq={}
    for f in raws:
        L=[norm(x) for x in hook_on_screen(f)]; L=[x for x in L if len(x)>3 and x!='airlearn']; ht=norm(heard[f]['text']); hb={w for w in (norm(x) for x in heard[f]['text'].split()) if len(w)>2}
        for c in scripts:
            h=max([sim(x,H[c]) for x in L] or [0]) if H[c] else 0; q=.5*sim(ht,T[c])+.5*len(hb&B[c])/max(3,len(B[c]|hb)); hk[f,c]=h if L else None; vq[f,c]=q; sc[f,c]=(.5*h+.5*q) if L else .8*q
    # the hook can be left over from the previous video: when the words clearly fit another script, the words win
    clash={}
    for f in raws:
        a=max(scripts,key=lambda c:sc[f,c]); b=max(scripts,key=lambda c:vq[f,c])
        if a!=b and vq[f,b]>1.35*vq[f,a]+.03: clash[f]=(a,b); sc[f,b]=max(sc[f,b],sc[f,a]+.05)
    res={}; free=set(scripts); left=set(raws)
    for v,f,c in sorted(((v,f,c) for (f,c),v in sc.items()),key=lambda x:-x[0]):
        if f in left and c in free: res[f]=[c,v,'']; left.discard(f); free.discard(c)
    n={}
    for f in raws:
        best=max(scripts,key=lambda c:sc[f,c]); c,v=res.get(f,(None,0))[:2] if f in res else (None,0)
        if best!=c and sc[f,best]>v+.12: res[f]=[best,sc[f,best],'another take of the same script']; c=best; v=sc[f,best]          # filmed more than once
        rest=max([sc[f,x] for x in scripts if x!=c] or [0]); m=re.search(r'air\s*(\d+)',os.path.basename(f),re.I); note=res[f][2]
        if hk[f,c] is None: note+=' | could not read the hook, matched by voice only'
        if f in clash and clash[f][1]==c: note+=f' | CODE NOT CERTAIN: the hook on screen belongs to {clash[f][0]}, but the words are from {c}'
        elif (hk[f,c] is not None and hk[f,c]<.6) or v<.35 or vq[f,c]<.40 or (not note and v-rest<.06): note+=f' | CODE NOT CERTAIN, second choice {max((x for x in scripts if x!=c),key=lambda x:sc[f,x])}'
        if m and 'air'+m.group(1) in scripts and 'air'+m.group(1)!=c:
            note=f' | file name says air{m.group(1)}, but the hook and voice fit {c} better' if v>sc[f,'air'+m.group(1)]+.12 else ''; c=c if note else 'air'+m.group(1)
        res[f]=[c,round(v,2),note.strip(' |')]
    for f in sorted(raws,key=lambda f:-res[f][1]):
        c=res[f][0]; n[c]=n.get(c,0)+1; res[f].append(c if n[c]==1 else f'{c}_V{n[c]}')
    return res
def listen(f):
    os.makedirs('wav',exist_ok=True); key=re.sub(r'\W+','_',os.path.basename(f))[:60]; a=audio(f,f'wav/{key}.wav'); S=phrases(env(a)); P=[(b,e,pk_words(a,b,e)) for b,e in S]
    return dict(a=a,S=S,P=P,text=' '.join(w for x in P for w,_ in x[2]))
def relisten(h,sc,lg):
    """finer pieces, and every piece that the fast model could not place is heard again by the bigger model"""
    a=h['a']; alltxt=norm(' '.join(clean_say(l['say']) for l in sc['lines']),lg); memo=h.setdefault('memo',{}); out=[]
    if lg not in PK: P=[(b,e,pk_words(a,b,e)) for b,e in phrases(env(a),gap=.10)]
    else: P=h['P']
    def fitness(t):
        if not t: return 0
        q=difflib.SequenceMatcher(None,t,alltxt,autojunk=False); return sum(x.size for x in q.get_matching_blocks() if x.size>=min(3,len(t)))/len(t)
    for b,e,w in P:
        best=fitness(''.join(norm(x) for x,_ in w))
        if best<.6 and lg not in PK and e-b>.25:
            if (b,e) not in memo: memo[b,e]=hear(whisper(lg),a[int(max(0,b-.1)*16000):int((e+.1)*16000)]).text.strip()
            R=memo[b,e]; ww=split_words(R); nn=[norm(x,lg) for x in ww]
            k=len(nn)//2                                         # the big model sometimes writes a short line down twice: too fast to be real
            if k and len(nn)%2==0 and sim(''.join(nn[:k]),''.join(nn[k:]))>.9 and sum(map(len,nn))>13*(e-b): ww,nn=ww[:k],nn[:k]
            if ww and fitness(''.join(nn))>best+.05 and sum(map(len,nn))<30*(e-b)+6:
                tot=sum(max(1,len(x)) for x in nn); c=0; w=[]
                for x,y in zip(ww,nn): w.append([x,b+(e-b)*c/tot]); c+=max(1,len(y))
        out.append((b,e,w))
    E_=np.convolve(env(a),np.ones(5)/5,'same')                    # a "word" that lasts far too long hides words the model skipped: listen there again
    for i,(b,e,w) in enumerate(out):
        o=[]
        for k,(x,t) in enumerate(w):
            t2=w[k+1][1] if k+1<len(w) else e; X=fit.expected(norm(x),None); o.append([x,t])
            if t2-t>max(1.0,X+.75) and not fit.sound(norm(x)):
                u=int((t+.6*X)*100); v=int(min(t2-.3,t+X+.5)*100)
                if v<=u: continue
                q=(u+int(np.argmin(E_[u:v])))/100
                if ('gap',q,t2) not in memo: memo['gap',q,t2]=pk_words(a,q,t2)
                g=[z for z in memo['gap',q,t2]]; o+=[[z[0],max(q,min(z[1],t2-.05))] for z in g] or [['',q]]
        out[i]=(b,e,o)
    eng=norm(' '.join(clean_say(l['say']) for l in sc['lines'] if re.search('[A-Za-z]{3}',clean_say(l['say']))))
    if lg not in PK and eng:                                     # the English lines in an Asian lesson: hear the unclear pieces once more as English
        for i,(b,e,w) in enumerate(out):
            if e-b>.45 and fitness(''.join(norm(x) for x,_ in w))<.45:
                if ('en',b,e) not in memo: memo['en',b,e]=hear(whisper('en'),a[int(max(0,b-.1)*16000):int((e+.1)*16000)]).text.strip()
                ww=[x for x in memo['en',b,e].split() if norm(x)]; h2=''.join(norm(x) for x in ww)
                if len(h2)>=4 and len(h2)<30*(e-b)+6 and difflib.SequenceMatcher(None,h2,eng,autojunk=False).find_longest_match().size>=max(4,.45*len(h2)):
                    tot=len(h2); c=0; w=[]
                    for x in ww: w.append([x,b+(e-b)*c/tot]); c+=len(norm(x))
                    out[i]=(b,e,w)
    return out
def plan_clip(f,sc,name,h,lang=None):
    """one raw clip + its script -> (plan, report). Everything is decided here, nobody has to look at it first."""
    lg=lang or sc['lang'] or 'en'; F=flips(f); D_=dur(f); P=relisten(h,sc,lg); bodyS=[(b,e) for b,e,_ in P]; bd0=[a if i%2==0 else b for i,(a,b) in enumerate(F)]
    keep=[]; lines=[]
    for i,L in enumerate(sc['lines']):
        n=norm(clean_say(L['say']),lg)
        if n: keep.append(i); lines.append((L['who'],n))
    twin=None
    for st in ('face','phone'):                                  # try both: does the clip open on his face or on the phone?
        bd=[(a if (i%2==0)==(st=='face') else b) for i,(a,b) in enumerate(F)]
        shot=lambda t,bd=bd,st=st:(None if not F else ('ME' if (int(np.searchsorted(bd,t))%2==0)==(st=='face') else 'AI'))
        P2=[]                                                    # a phrase that runs through a flip is two phrases
        for b,e,w in P:
            c=[] if w else [x for x in bd if b+.12<x<e-.12]; q=[b]+c+[e]      # only when nothing could be made out of it
            for u,v in zip(q,q[1:]): P2.append((u,v,[x for x in w if u<=x[1]<v or (v==e and x[1]>=v)]))
        A_=fit.atoms(P2,lambda x:norm(x,lg),lambda t:None if any(u-.05<=t<=v for u,v in F) else shot(t)); R,T,score=fit.fit_lines(lines,A_,not F or len({w for w,_ in lines})<2)
        if twin is None or score>twin[0]+.01: other=twin[0] if twin else None; twin=(score,st,A_,R,T,P2,shot,other)
        else: twin=twin[:7]+(score,)
        if not F: break
    score,start,A_,R,T,P2,shot,other=twin; S=[(b,e) for b,e,_ in P2]
    cuts,extra,unsure=fit.leftovers(R,A_,lines); wl=[[norm(w,lg) for w in split_words(clean_say(sc['lines'][i]['say']))] for i in keep]; gone,c2=fit.repeats(R,A_,lines); cuts+=c2+[x for x in fit.stammers(R,A_,wl,T) if not any(u<=x[0]<v for u,v,_ in c2)]
    ends=max([A_[r[1]-1].e for r in R if r]+[0]); lastflip=F[-1][1] if F else 1e9
    cuts=[c for c in cuts if not(c[0]>=lastflip-.25 and c[0]>=ends-.01)]; extra=[x for x in extra if not(x[0]>=lastflip-.25 and x[0]>=ends-.01)]
    caps=[]; who=[]; missing=[]; weak=[]; L_=STYLE['lead']; on=[a.b for a in A_ if a.on]; pt=-1
    ex=sorted(extra)
    def put(t,big,sub,w):
        nonlocal pt
        t=max(t,pt+.12); caps.append([round(t,2),big,sub]); who.append(w); pt=t
    for (i,r),s_,(w,n) in zip(zip(keep,R),T,lines):
        L=sc['lines'][i]
        if not r: missing.append(dict(line=clean_say(L['say']),who=w)); continue
        own=[k for k in range(*r) if k not in gone]; a,b=A_[own[0]],A_[own[-1]]
        while ex and ex[0][0]<a.b: x=ex.pop(0); put(x[0]-L_,x[1],None,x[2] or w)
        if s_<.34 and not fit.sound(n): weak.append(dict(t=a.b,line=clean_say(L['say'])))
        c=line_caps(L,lg); seg=[]
        for x in [A_[k] for k in own]:
            if seg and x.b-seg[-1][1]<.03: seg[-1][1]=x.e
            else: seg.append([x.b,x.e])
        al,_=align([(t,u,0) for t,u in c],[[x.w,x.b] for x in [A_[k] for k in own] if x.n],seg,lg)
        for k,((big,sub),(t,_c)) in enumerate(zip(c,al)):
            if k==0: t=a.b-(L_ if a.on else 0)
            else:
                near=min(on,key=lambda x:abs(x-t))
                if a.b<near<b.e and abs(near-t)<.14 and near-L_>pt+.12: t=near-L_
                q=[x for x in seg if x[0]<t<=x[1]]; nx=[x[0] for x in seg if x[0]>t]
                if q and nx and q[0][1]-t<.12 and t-q[0][0]>.15: t=nx[0]-L_
            put(t,big,sub,w)
    for x in ex: put(x[0]-L_,x[1],None,x[2] or 'ME')
    # ending: a short look back at his face
    last=F[-1][1] if F else D_; used=[A_[r[1]-1].e for r in R if r]; endsay=max(used+[x[1] for x in unsure if x[0]<last-.25]+[x[0]+.3 for x in extra] or [S[-1][1]])
    react=[(b,e) for b,e in S if b>=max(last-.25,endsay-.01)][:2] if F else []; faceend=shot(D_-.1)!='AI'
    if not F: r=None; seg=[x for x in S if x[0]<endsay+.01 or x[1]-x[0]>.26]
    elif not faceend: r=None; seg=S
    elif react: r=[max(last,react[0][0]-.28),min(D_-.04,react[-1][1]+.42)]; seg=[x for x in S if x[0]<react[0][0]-.01]
    elif endsay<last: r=[last,min(D_-.04,last+.75)]; seg=S
    else: r=[endsay+STYLE['tail'],min(D_-.04,endsay+.5)]; seg=[x for x in S if x[0]<endsay]
    cuts=[c for c in cuts if not r or c[0]<r[0]]
    segs=[[round(a,2),round(b,2)] for a,b in seg]; drop=[[round(b-(.02 if y!='breath' else .06),2),round(e-(.05 if y in('stammer','false start') or (y=='said twice' and any(abs(x.b-e)<.01 for x in A_)) else -.06),2),y] for b,e,y in cuts]
    plan=dict(code=name,raw=os.path.abspath(f),lang=lg,flips=F,segs=segs,drop=[x[:2] for x in drop],reaction=[round(x,2) for x in r] if r else None,caps=caps,who=who,hook=None,start=start)
    tr=run('ffprobe','-v','error','-select_streams','v','-show_entries','stream=color_transfer','-of','csv=p=0',f).stdout.decode()
    rep=dict(missing=missing,weak=weak,cuts=[dict(b=a,e=b,why=y) for a,b,y in drop],extra=[x[1] for x in extra],unsure=[dict(b=b,e=e,heard=t) for b,e,t in unsure],
             shots_unsure=bool(F and len({w for w,_ in lines})>1 and other is not None and score-other<.35),hdr='b67' in tr or '2084' in tr,score=round(float(score),2))
    return plan,rep
def draft(raws,scripts,lang=None,outdir='plans',only_match=False):
    os.makedirs(outdir,exist_ok=True); heard={f:listen(f) for f in raws}; match=match_clips(raws,scripts,heard)
    if only_match:
        for f in raws: print(f'{os.path.basename(f)} -> {match[f][3]} ({match[f][1]}) {match[f][2]}')
        return match
    for f in raws:
        code,conf,note,name=match[f]
        if conf<.2: print(f'\n## {os.path.basename(f)}: NO SCRIPT FOUND | heard: {heard[f]["text"][:200]}'); continue
        plan,rep=plan_clip(f,scripts[code],name,heard[f],lang); json.dump(plan,open(f'{outdir}/{name}.json','w'),ensure_ascii=False,indent=0)
        print(f'\n## {name} <- {os.path.basename(f)} (match {conf}{", "+note if note else ""}) {plan["lang"]}'); print('  ',json.dumps(rep,ensure_ascii=False))

# ---------- render ----------
def font_for(t):
    if any(0x0600<=ord(c)<=0x06ff for c in t): return ASSETS+'/NotoSansArabic-SemiBold.ttf',0
    if any(ord(c)>0x2E80 for c in t):
        p=run('fc-match','-f','%{file}|%{index}','Noto Sans CJK JP:medium').stdout.decode().split('|'); return p[0],int(p[1] or 0)
    if any(0x0900<=ord(c)<=0x0e7f for c in t):
        p=run('fc-match','-f','%{file}|%{index}','sans:lang='+('th' if any(0x0e00<=ord(c) for c in t) else 'hi')).stdout.decode().split('|'); return p[0],int(p[1] or 0)
    return ASSETS+'/Montserrat-Medium.ttf',0
def cap_png(t,sub,p,hook=None):
    from PIL import Image,ImageDraw,ImageFont
    im=Image.new('RGBA',(W,H),(0,0,0,0)); d=ImageDraw.Draw(im)
    def put(t,size,y,mx,st):
        f,ix=font_for(t); ft=ImageFont.truetype(f,size,index=ix); w=ft.getlength(t)
        if w>mx: ft=ImageFont.truetype(f,int(size*mx/w),index=ix)
        d.text((W/2,y*H),t,font=ft,fill='white',anchor='ms',stroke_width=st,stroke_fill='black')
    if hook:                                                     # only for raw clips filmed without the hook bar
        d.rectangle([0,int(.30*H)-48,W,int(.30*H)+49],fill=(0,0,0,153)); f,ix=font_for(hook); ft=ImageFont.truetype(f,42,index=ix); d.text((W/2,.30*H),hook,font=ft,fill='white',anchor='mm')
    if t: put(t,STYLE['size'],STYLE['y'],W*.84,STYLE['stroke'])
    if sub: put(sub,STYLE['sub_size'],STYLE['sub_y'],W*.86,STYLE['sub_stroke'])
    im.save(p)
def timeline(P):
    L,Tl=STYLE['lead'],STYLE['tail']; D_=fr(dur(P['raw']))-1; segs=[]
    for a,b in P['segs']:
        parts=[(a,b)]
        for x,y in P.get('drop',[]): parts=[q for p in parts for q in ([(p[0],min(p[1],x))] if p[0]<x else [])+([(max(p[0],y),p[1])] if p[1]>y else []) if q[1]-q[0]>.05]
        segs+=parts
    S=[]
    for a,b in segs:
        a,b=fr(a-L),min(fr(b+Tl),D_)
        if S and a<S[-1][1]: a=S[-1][1]
        if b>a: S.append((a,b))
    if P.get('reaction'):
        a,b=fr(P['reaction'][0]),min(fr(P['reaction'][1]),D_); a=max(a,S[-1][1]); S.append((a,b))
    F=P['flips']; ph=1 if P.get('start','face')=='face' else 0; phone=lambda k:k%2==ph          # shot k shows the phone?
    bd=[fr(s if phone(i+1) else e) for i,(s,e) in enumerate(F)]
    good=[(0 if k==0 else fr(F[k-1][1]), D_ if k==len(F) else fr(F[k][0])) for k in range(len(F)+1)]
    def speaker(a,b):
        w=[P['who'][i] for i,c in enumerate(P['caps']) if i<len(P['who']) and a-4<=fr(c[0])<b]; return w[0] if w else None
    pieces=[]
    for a,b in S:
        slip=None                                                # your word starts while the picture is still frozen
        for k in [k for k in range(1,len(bd)+1) if not phone(k)]:
            lo=bd[k-1]
            if a<lo<b and (lo-a)/(b-a)>.35 and speaker(a,b)=='ME' and good[k][1]-lo>=b-a: slip=k
        if slip: pieces.append((slip,a,b)); continue
        cur=a
        for k,x in enumerate(bd+[10**9]):
            p,q=max(cur,0 if k==0 else bd[k-1]),min(b,x)
            if q>p: pieces.append((k,p,q)); cur=q
    vid=[];i=0;notes=[]
    while i<len(pieces):
        k,p,q=pieces[i]; gs,ge=good[k]
        if phone(k):                                             # phone shot: one continuous take, no lip sync needed
            j=i;N=0
            while j<len(pieces) and pieces[j][0]==k: N+=pieces[j][2]-pieces[j][1]; j+=1
            if N<=ge-gs: x=min(max(p,gs),ge-N); vid.append((x,x+N,N,0))
            elif ge-gs<.35*N and k>0 and N<=45 and good[k-1][1]-max(good[k-1][0],vid[-1][1] if vid else 0)>=.35*N:      # two flips right after each other: stay on the shot before
                e_=good[k-1][1]; b_=max(good[k-1][0],vid[-1][1] if vid else 0,e_-N); vid.append((b_,e_,N,0)); notes.append('very short shot skipped')
            else: vid.append((gs,ge,N,0)); notes.append(f'phone {gs/60:.1f}s at {(ge-gs)/N:.2f}x')
            i=j
        else:
            if p<gs: vid.append((gs,min(gs+q-p,D_),q-p,0))
            else: vid.append((p,q,q-p,1))
            i+=1
    return S,vid,notes
def overlay(t,sub,p,hook,full):
    """caption -> small YUV patch with alpha, so only the caption area is touched per frame"""
    import cv2
    cap_png(t,sub,p,hook); im=cv2.imread(p,-1); al=im[...,3]; ys,xs=np.where(al>0); y0,y1,x0,x1=ys.min()//2*2,(ys.max()+2)//2*2,xs.min()//2*2,(xs.max()+2)//2*2
    g=im[y0:y1,x0:x1,0].astype(np.float32); A=al[y0:y1,x0:x1].astype(np.float32)/255; lo,sc=(0,1) if full else (16,219/255)
    e=im[y0:y1,x0:x1,:3]; yuv=cv2.cvtColor(e,cv2.COLOR_BGR2YUV).astype(np.float32); half=lambda z:cv2.resize(z,None,fx=.5,fy=.5,interpolation=cv2.INTER_AREA); Ah=half(A)
    return dict(y0=y0,y1=y1,x0=x0,x1=x1,ia=1-A,ya=(yuv[...,0]*sc+lo)*A,ih=1-Ah,ua=half(yuv[...,1]*A),va=half(yuv[...,2]*A))
def stamp(F,o):
    y,u,v=F; s=(slice(o['y0'],o['y1']),slice(o['x0'],o['x1'])); h=(slice(o['y0']//2,o['y1']//2),slice(o['x0']//2,o['x1']//2))
    y[s]=(y[s]*o['ia']+o['ya']+.5).astype(np.uint8); u[h]=(u[h]*o['ih']+o['ua']+.5).astype(np.uint8); v[h]=(v[h]*o['ih']+o['va']+.5).astype(np.uint8)
def between(A,B,al,cache):
    """in-between frame for slowed phone shots (optical flow at quarter size)"""
    import cv2
    if cache.get('k')!=(id(A),id(B)):
        a,b=(cv2.resize(x[0],(W//4,H//4),interpolation=cv2.INTER_AREA) for x in(A,B)); cache['k']=(id(A),id(B))
        fl=cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST).calc(a,b,None); fl=cv2.GaussianBlur(fl,(0,0),3)
        cache['f']=cv2.resize(fl,(W//2,H//2)); cache['g']=np.stack(np.meshgrid(np.arange(W//2,dtype=np.float32),np.arange(H//2,dtype=np.float32)),-1)
    f,g=cache['f'],cache['g']; out=[]
    m1h=(g-f*2*al); m2h=(g+f*2*(1-al))
    for k in range(3):
        if k==0: M1,M2=(cv2.resize(z*2+.5,(W,H),interpolation=cv2.INTER_LINEAR) for z in(m1h,m2h))
        else: M1,M2=m1h,m2h
        p=cv2.remap(A[k],M1,None,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE); q=cv2.remap(B[k],M2,None,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE); out.append(cv2.addWeighted(p,1-al,q,al,0))
    return out
def build(code):
    import cv2,soundfile as sf
    P=json.load(open(f'plans/{code}.json'))
    if len(P['who'])!=len(P['caps']): print(code,'NOT RENDERED: "who" and "caps" have different lengths, fix the plan'); return
    S,vid,notes=timeline(P); tmp=f'tmp/{code}'; os.makedirs(tmp,exist_ok=True); os.makedirs('out',exist_ok=True)
    tot=sum(b-a for a,b in S); assert tot==sum(v[2] for v in vid),'timeline mismatch'
    def m(t):
        acc=0;f=fr(t)
        for a,b in S:
            if f<a: return acc
            if f<b: return acc+f-a
            acc+=b-a
        return acc
    end=tot-(S[-1][1]-S[-1][0]) if P.get('reaction') else tot; C=[]
    for i,c in enumerate(P['caps']):
        a=0 if i==0 else m(c[0]); b=m(P['caps'][i+1][0]) if i+1<len(P['caps']) else end; b=min(b,end)
        if c[1] and b>a: C.append((a,b,c[1],c[2] if len(c)>2 else None))
    for i in range(len(C)-1):
        a,b,x,y=C[i]; a2,b2,x2,y2=C[i+1]
        if b-a<14 and a2==b and b2-b>=28-(b-a): C[i]=(a,a+14,x,y); C[i+1]=(a+14,b2,x2,y2)
    # sound: cut in one go with tiny fades
    pcm=np.frombuffer(run('ffmpeg','-v','error','-i',P['raw'],'-vn','-ac','1','-ar','48000','-f','f32le','-').stdout,np.float32); seg=[]
    ramp=np.linspace(0,1,384,dtype=np.float32)
    for p,q in S:
        x=pcm[p*800:q*800].copy(); x=np.pad(x,(0,(q-p)*800-len(x)))
        if len(x)>800: x[:384]*=ramp; x[-384:]*=ramp[::-1]
        seg.append(x)
    snd=np.concatenate(seg); sf.write(f'{tmp}/a.wav',snd,48000)
    # picture: which raw frame belongs to every output frame
    T=pts(P['raw']); src=[];o=0; sync=[]
    for p,q,N,face in vid:
        slow=(q-p)/N
        for i in range(N):
            t=(p+(i//2*2 if slow<.8 else i)*slow)/60+.002; j=max(0,int(np.searchsorted(T,t,side='right'))-1); hi=(q-1)/60+.002
            if slow<.8 and j+1<len(T) and T[j+1]<=hi and T[j+1]-T[j]<.12:
                al=(t-T[j])/(T[j+1]-T[j]); src.append((j,0) if al<.12 else (j+1,0) if al>.88 else (j,round(float(al),2)))
            else: src.append((j,0))
            if face: sync.append(abs(T[j]-t))
    lastuse={}
    for k,(j,al) in enumerate(src):
        lastuse[j]=max(k,lastuse.get(j,0))
        if al: lastuse[j+1]=max(k,lastuse.get(j+1,0))
    info=json.loads(run('ffprobe','-v','error','-select_streams','v','-show_entries','stream=color_range,color_space,color_transfer,color_primaries','-of','json',P['raw']).stdout)['streams'][0]; full=info.get('color_range')=='pc'
    ov=[overlay(t,s,f'{tmp}/{i}.png',None,full) for i,(_,_,t,s) in enumerate(C)]; hk=overlay(None,None,f'{tmp}/h.png',P['hook'],full) if P.get('hook') else None
    who=[-1]*tot
    for i,(a,b,_,_) in enumerate(C): who[a:b]=[i]*(b-a)
    dec=subprocess.Popen(['ffmpeg','-v','error','-i',P['raw'],'-an','-vsync','0','-vf',f'scale={W}:{H}:force_original_aspect_ratio=increase:flags=bicubic,crop={W}:{H}','-pix_fmt','yuvj420p' if full else 'yuv420p','-f','rawvideo','-'],stdout=subprocess.PIPE,bufsize=1<<24)
    col=[]
    for k,o_ in(('color_range','-color_range'),('color_space','-colorspace'),('color_transfer','-color_trc'),('color_primaries','-color_primaries')):
        if info.get(k) and info[k]!='unknown': col+=[o_,info[k]]
    out=f'out/{code}.mp4'
    enc=subprocess.Popen(['ffmpeg','-v','error','-y','-f','rawvideo','-pix_fmt','yuvj420p' if full else 'yuv420p','-s',f'{W}x{H}','-r','60','-i','-','-i',f'{tmp}/a.wav','-c:v','libx264','-preset',os.environ.get('AIRLEARN_PRESET','veryfast'),'-crf',os.environ.get('AIRLEARN_CRF','18'),'-r','60',*col,'-c:a','aac','-b:a','192k','-movflags','+faststart',out],stdin=subprocess.PIPE,stderr=subprocess.PIPE,bufsize=0)
    sz=W*H*3//2; buf={}; nxt=0; prev=None; data=None; cache={}; th=[]; luma=[]
    mids={(a+b)//2:i for i,(a,b,_,_) in enumerate(C)}; mids[tot-6]=-1
    look={}; acc=0; shots=[]
    for p,q,N,face in vid:
        if N>24: look[acc+N//2]=face; look[acc+N//4]=face
        acc+=N
    def frame(j):
        nonlocal nxt
        while nxt<=j:
            d=dec.stdout.read(sz)
            if len(d)<sz: break
            if nxt in lastuse:
                a=np.frombuffer(d,np.uint8); buf[nxt]=[a[:W*H].reshape(H,W),a[W*H:W*H*5//4].reshape(H//2,W//2),a[W*H*5//4:].reshape(H//2,W//2)]
            nxt+=1
        return buf[j] if j in buf else buf[max(buf)]
    for k,(j,al) in enumerate(src):
        key=(j,al,who[k])
        if key!=prev:
            F=frame(j)
            F=between(F,frame(j+1),al,cache) if al else [x.copy() for x in F]
            if hk: stamp(F,hk)
            if who[k]>=0: stamp(F,ov[who[k]])
            data=F; prev=key; lum=float(F[0][::24,::24].mean())
            for x in [x for x in buf if lastuse[x]<k]: del buf[x]
        luma.append(lum)
        if k in look: shots.append((look[k],round(float((data[2][H//10:H*2//5]>198).mean()),4)))      # share of bright red: the Airlearn cat's shirt
        if k in mids: th.append((k,[cv2.resize(x,(118,210),interpolation=cv2.INTER_AREA) for x in data]))
        for x in data: enc.stdin.write(x)
    enc.stdin.close(); err=enc.stderr.read().decode(); enc.wait(); dec.kill()
    if enc.returncode: print(code,'RENDER FAILED',err[-600:]); return
    ims=[]
    for k,(y,u,v) in th:
        x=cv2.cvtColor(np.stack([y,u,v],-1),cv2.COLOR_YUV2BGR)[46:185].copy(); cv2.putText(x,f'{k/60:.1f}',(3,11),0,.36,(0,255,255),1); ims.append(x)
    np.savez_compressed(f'{tmp}/th.npz',np.stack(ims))
    json.dump(dict(C=C,tot=tot,luma=[round(x) for x in luma],sync=round(max(sync or [0]),3),src=src,shots=shots),open(f'{tmp}/r.json','w'),ensure_ascii=False); print(f'{code}: {dur(P["raw"]):.1f}s -> {tot/60:.1f}s, {len(C)} captions'+(f' | slowed: {"; ".join(notes)}' if notes else ''))

# ---------- check ----------
def check_one(c):
    import soundfile as sf
    R=json.load(open(f'tmp/{c}/r.json')); bad=[]; f=f'out/{c}.mp4'
    q=run('ffprobe','-v','error','-count_packets','-show_entries','stream=codec_type,nb_read_packets,duration','-of','json',f).stdout; st={x['codec_type']:x for x in json.loads(q)['streams']}
    if int(st['video']['nb_read_packets'])!=R['tot']: bad.append(f"length {st['video']['nb_read_packets']} vs {R['tot']} frames")
    if abs(float(st['video']['duration'])-float(st['audio']['duration']))>.05: bad.append('sound and picture differ in length')
    L=np.array(R['luma']); dk=[round(i/60,2) for i in range(len(L)) if L[i]<.62*np.median(L)]
    if dk: bad.append(f'dark frames at {dk[:4]}')
    k=0
    for i in range(1,len(R['src'])+1):
        if i==len(R['src']) or R['src'][i]!=R['src'][k]:
            if i-k>=14: bad.append(f'frozen {k/60:.2f}s for {(i-k)/60:.2f}s')
            k=i
    if R['sync']>.06: bad.append(f"lip sync off by up to {R['sync']:.2f}s")
    fa=[n for w,n in R['shots'] if w]; pa=[n for w,n in R['shots'] if not w]
    if fa and pa and np.mean(fa)>3*np.mean(pa)+.0002: bad.append('face and phone shots look swapped: change "start" in the plan and build again')
    a=audio(f,f'tmp/{c}/o.wav'); S=phrases(env(a),28,.05,False); g=[(round(x[1],2),round(y[0]-x[1],2)) for x,y in zip(S,S[1:]) if y[0]-x[1]>.4]
    if g: bad.append(f'long pauses {g}')
    if S[0][0]>.15: bad.append(f'starts late {S[0][0]:.2f}s')
    sh=[(round(a/60,2),t) for a,b,t,_ in R['C'] if b-a<10]
    if sh: bad.append(f'very short captions {sh}')
    return R,bad
def check(codes,cols=14):
    import cv2; rows=[];n=0
    for c in codes:
        R,bad=check_one(c)
        print(f'{c}: {R["tot"]/60:.1f}s '+('OK' if not bad else 'CHECK: '+' | '.join(bad)))
        if not(bad or FULL or c==codes[0]):
            if c!=codes[-1]: continue
        else:
          ims=list(np.load(f'tmp/{c}/th.npz')['arr_0']); w=ims[0].shape[1]
          while len(ims)%cols: ims.append(np.zeros_like(ims[0]))
          bar=np.zeros((16,w*cols,3),np.uint8); cv2.putText(bar,c,(4,12),0,.45,(255,255,255),1); rows.append(np.vstack([bar]+[np.hstack(ims[i:i+cols]) for i in range(0,len(ims),cols)]))
        if rows and (len(rows)==5 or c==codes[-1]):
            n+=1; cv2.imwrite(f'check_{n}.jpg',np.vstack(rows),[1,80]); print(f'-> check_{n}.jpg'); rows=[]

if __name__=='__main__':
    if len(sys.argv)<2: sys.exit(__doc__)
    cmd,a=sys.argv[1],sys.argv[2:]; lang=None; FULL='--full' in a; a=[x for x in a if x!='--full']
    if '--lang' in a: i=a.index('--lang'); lang=a[i+1]; del a[i:i+2]
    if cmd=='scripts':
        s=json.load(open('scripts.json')) if os.path.exists('scripts.json') else {}; n=parse_scripts(a); s.update(n); json.dump(s,open('scripts.json','w'),ensure_ascii=False,indent=0)
        for c,d in n.items(): print(c,d['lang'],len(d['lines']),'lines |',d['hook'][:60])
    elif cmd=='match': draft(a,json.load(open('scripts.json')),lang,only_match=True)
    elif cmd=='draft':
        os.dup2(os.open('draft.log',os.O_WRONLY|os.O_CREAT|os.O_TRUNC),2)                       # model chatter goes to draft.log
        try: draft(a,json.load(open('scripts.json')),lang)
        except Exception: import traceback; print(traceback.format_exc()); sys.exit(1)
    elif cmd in('build','check'):
        codes=a or sorted(os.path.basename(x)[:-5] for x in glob.glob('plans/*.json'))
        if cmd=='build': [build(c) for c in codes]
        else: check([c for c in codes if os.path.exists(f'out/{c}.mp4')])
    else: sys.exit(__doc__)
