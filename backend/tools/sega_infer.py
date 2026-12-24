"""Isolated SEGA EATD checkpoint inference. No LLM, microphone or application DB.

Loads the author's separately installed reference code/weights; does not vendor them.
Input NPZ requires text/audio/question/gender/emotion with the author's aligned layout.
"""
import argparse,hashlib,io,json,os,sys
from pathlib import Path
from contextlib import nullcontext
from unittest.mock import patch

PIN='0514201653d71728015cf4aea2816c9151b94f71'
CHECKPOINT_SHA='f9b427f3928a56fde91e25265eea5aac8677e5fd4c369f2cb2ebac438cfbc8bd'

def run(args):
    import numpy as np
    import torch
    requested = os.getenv('ROBOT_CARE_SEGA_DEVICE', 'auto').strip().lower()
    if requested not in ('auto', 'cpu', 'cuda'):
        raise ValueError('invalid_sega_device')
    threads = int(os.getenv('ROBOT_CARE_SEGA_THREADS', '2'))
    if threads < 1:
        raise ValueError('invalid_sega_threads')
    torch.set_num_threads(threads)
    device = requested
    if requested == 'auto':
        device = 'cuda' if torch.cuda.is_available() else 'cpu'
    elif requested == 'cuda' and not torch.cuda.is_available():
        raise RuntimeError('sega_cuda_unavailable')
    revision = args.reference / 'SOURCE_COMMIT.txt'
    if revision.is_file() and revision.read_text(encoding='utf-8-sig').strip() != PIN:
        raise ValueError('reference_revision_mismatch')
    root=args.reference/'EATD/3-model'
    sys.path.insert(0,str(root));sys.path.insert(0,str(root/'scripts'))
    checkpoint=root/'checkpoints/sega_best.pt'
    digest=hashlib.sha256(checkpoint.read_bytes()).hexdigest()
    if digest!=CHECKPOINT_SHA:raise ValueError('checkpoint_digest_mismatch')
    ck=torch.load(checkpoint,map_location='cpu',weights_only=True)
    for name,value in ck['env'].items():
        if value!='':os.environ[name]=str(value)
    config=dict(ck['config']);config['cuda']=device=='cuda'
    names=['text','audio','question','gender','emotion']
    if args.fixture:
        import train as T
        raw=T.load_dataset(T.DATA)
        folds=[list(map(int,line.split())) for line in Path(T.FOLDSPLIT).read_text('utf-8').splitlines()]
        heldout=[i for i in range(len(raw[-1])) if i not in folds[0]]
        data=T.get_eatd_mm_data(heldout,raw,'test')
        values={n:data[n+'_feature'][:1] for n in names}
        source='author_heldout_feature_fixture'
    else:
        feature_input=io.BytesIO(sys.stdin.buffer.read(16*1024*1024+1)) if args.features_stdin else args.features
        if args.features_stdin and feature_input.getbuffer().nbytes>16*1024*1024:
            raise ValueError('features_too_large')
        with np.load(feature_input,allow_pickle=False) as data:
            values={n:data[n] for n in names}
            record_ids=data['record_ids'];question_ids=data['question_record_ids']
            if record_ids.shape!=(3,) or question_ids.shape!=(3,) or record_ids.dtype.kind not in 'iu' or question_ids.dtype.kind not in 'iu':
                raise ValueError('source_record_ids_required')
        source='manual_aligned_features_unverified'
    for name,width in [('text',768),('audio',88),('question',768)]:
        v=values[name]
        if v.ndim!=4 or v.shape[0]!=1 or v.shape[1]!=3 or not 1<=v.shape[2]<=2048 or v.shape[3]!=width:
            raise ValueError('feature_shape_invalid')
    if values['emotion'].shape!=(1,3,7) or values['gender'].shape not in ((1,),(1,1)):
        raise ValueError('auxiliary_feature_shape_invalid')
    if not all(np.issubdtype(v.dtype,np.number) and np.isfinite(v).all() for v in values.values()):
        raise ValueError('nonfinite_features')
    if not np.isin(values['gender'],[0,1]).all():raise ValueError('gender_feature_missing')
    if not np.allclose(values['emotion'].sum(-1),1,atol=1e-3):raise ValueError('emotion_probabilities_invalid')
    # The pinned GraphFusion moves two internal tensors to CUDA unconditionally.
    # Limit the compatibility shim to this isolated model process and forward pass.
    compatibility = (patch.object(torch.Tensor, 'cuda', lambda tensor, *a, **kw: tensor.cpu())
                     if device == 'cpu' else nullcontext())
    with compatibility:
        from models.graph_fusion import GraphFusion
        model=GraphFusion(config,None,None).to(device)
        # For a submitted sample use a single explicit fold; no mixing of evaluation protocols.
        model.load_state_dict(ck['folds'][1]['state_dict'],strict=True);model.eval()
        with torch.inference_mode():
            output,_,_=model(*[torch.from_numpy(values[n]).float().to(device) for n in names],'test')
            logits=output.detach().cpu().numpy()[0]
    if not np.isfinite(logits).all():raise ValueError('nonfinite_model_output')
    return dict(status='succeeded',engine='SEGA-EATD-author-checkpoint',source_kind=source,
        reference_commit=PIN,checkpoint_sha256=digest,fold=1,device=device,
        model_class=int(np.argmax(logits)),logits=[float(x) for x in logits],
        experimental=True,clinical_validation=False,formal_assessment=False,
        automatic_questionnaire_trigger=False,
        record_ids=[] if args.fixture else record_ids.tolist(),question_record_ids=[] if args.fixture else question_ids.tolist(),
        limitation='作者中文访谈特征域的实验输出，不能等同当前用户诊断或量表分数。')

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--reference',type=Path,required=True)
    group=p.add_mutually_exclusive_group(required=True);group.add_argument('--fixture',action='store_true');group.add_argument('--features',type=Path);group.add_argument('--features-stdin',action='store_true')
    args=p.parse_args()
    try:result=run(args)
    except Exception as exc:
        # No private features, tokens or provider errors in process output.
        result=dict(status='failed',error_type=type(exc).__name__)
    print(json.dumps(result,ensure_ascii=False));raise SystemExit(0 if result['status']=='succeeded' else 2)
