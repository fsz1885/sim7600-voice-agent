import {useEffect, useState} from 'react';

export type VoiceProvider = string;
type Provider = {id:VoiceProvider;label:string;ready:boolean;detail:string};
type ProviderList = {default:VoiceProvider;providers:Provider[]};
type Stats = {
  voice_provider?:VoiceProvider; task_id?:string; status?:string; turns?:number;
  first_audio_ms?:number|null; interruptions?:number; usage_seconds?:number|null;
};
export type TaskEvent = {id:number;type:string;time:number;payload:Stats & {message?:string}};
type Phone = Stats & {status:string;sent_bytes?:number;received_bytes?:number;error?:string};
type TestResult = {ok:boolean;message:string};
type Props = {
  api:(path:string,body?:unknown)=>Promise<any>;
  busy:boolean;
  attempt:(fn:()=>Promise<void>)=>Promise<void>;
  openTask:(id:string)=>Promise<void>;
  provider:VoiceProvider;
  selectProvider:(value:VoiceProvider)=>void;
  lastCall?:TaskEvent;
};

const states:Record<string,string> = {idle:'待机',preparing:'准备中',dialing:'拨号中',active:'通话中',stopping:'正在释放',ended:'已结束',stopped:'已停止',error:'失败'};
export function schemeName(id:VoiceProvider='legacy',label?:string){
  if(id==='legacy')return 'A · '+(label||'原方案');
  if(id==='qwen_live')return 'B · '+(label||'千问 Live');
  return label||id;
}

function value(n:number|null|undefined,unit:string){
  return n==null?'—':n.toLocaleString('zh-CN',{maximumFractionDigits:2})+unit;
}

function Comparison({calls,providers,openTask}:{calls:Partial<Record<VoiceProvider,Stats>>;providers:Provider[];openTask:Props['openTask']}){
  if(!Object.keys(calls).length)return null;
  const schemes=[...new Set([...providers.map(p=>p.id),...Object.keys(calls)])];
  return <details className="phoneComparison">
    <summary>通话对比 · 各方案最近查看的记录</summary>
    <small>打开历史电话任务可替换对应列，横线表示暂无数据。首包从硬件 PCM 开启计时，直到硬件服务接收首段音频。<br/>打断信号含手动操作。A 还统计语音能量触发，B 统计模型触发，次数无法直接衡量误打断率。</small>
    <div className="comparisonScroll"><table aria-label="电话语音方案对比">
      <thead><tr><th scope="col">指标</th>{schemes.map(id=><th key={id} scope="col">{schemeName(id,providers.find(p=>p.id===id)?.label)}</th>)}</tr></thead>
      <tbody>
        <tr><th scope="row">电话任务</th>{schemes.map(id=>{
          const call=calls[id];
          return <td key={id}>{call?.task_id?<button onClick={()=>openTask(call.task_id!)}>{states[call.status||'ended']} · {call.task_id.slice(0,6)} ↗</button>:'—'}</td>;
        })}</tr>
        <tr><th scope="row">首包</th>{schemes.map(id=><td key={id}>{value(calls[id]?.first_audio_ms,' ms')}</td>)}</tr>
        <tr><th scope="row">打断信号</th>{schemes.map(id=><td key={id}>{value(calls[id]?.interruptions,' 次')}</td>)}</tr>
        <tr><th scope="row">识别轮次</th>{schemes.map(id=><td key={id}>{value(calls[id]?.turns,' 轮')}</td>)}</tr>
        <tr><th scope="row">服务用量</th>{schemes.map(id=><td key={id}>{value(calls[id]?.usage_seconds,' 秒')}</td>)}</tr>
      </tbody>
    </table></div>
  </details>;
}

export function PhonePanel({api,busy,attempt,openTask,provider,selectProvider,lastCall}:Props){
  const [phone,setPhone]=useState<Phone>({status:'idle'});
  const [online,setOnline]=useState(false);
  const [number,setNumber]=useState(''),[goal,setGoal]=useState('进行双向语音测试，确认对方能听清，然后简短回答问题。');
  const [config,setConfig]=useState<ProviderList|null>(null),[loading,setLoading]=useState(true);
  const [testing,setTesting]=useState(false),[test,setTest]=useState<TestResult|null>(null);
  const [calls,setCalls]=useState<Partial<Record<VoiceProvider,Stats>>>({});
  const active=['preparing','dialing','active','stopping'].includes(phone.status);
  const selected=config?.providers.find(p=>p.id===provider);
  const providers=config?.providers??[];
  const options=selected?providers:[...providers,{id:provider,ready:false,label:'',detail:'请刷新电话配置或切换可用方案。'}];

  async function refresh(){
    setLoading(true);setTest(null);
    try{setConfig(await api('/phone/providers'));}
    catch{setConfig(null);}
    finally{setLoading(false);}
  }
  useEffect(()=>{refresh();},[]);
  useEffect(()=>{
    const poll=()=>api('/phone').then(data=>{setPhone(data);setOnline(true);}).catch(()=>setOnline(false));
    poll();const timer=window.setInterval(poll,1000);
    return()=>window.clearInterval(timer);
  },[]);
  // Keep one snapshot per scheme in memory. Polling an unchanged call must not
  // overwrite a comparison the user has just selected from task history.
  useEffect(()=>{
    if(phone.task_id&&!active&&phone.status!=='idle'){
      setCalls(old=>({...old,[phone.voice_provider||'legacy']:phone}));
    }
  },[phone.task_id,phone.status]);
  useEffect(()=>{
    if(lastCall?.payload.task_id){
      const stats=lastCall.payload;
      setCalls(old=>({...old,[stats.voice_provider||'legacy']:stats}));
    }
  },[lastCall?.id]);

  async function testConnection(){
    setTesting(true);setTest(null);
    try{setTest(await api('/phone/providers/qwen_live/test',{}));}
    catch(e){setTest({ok:false,message:String(e)});}
    finally{setTesting(false);}
  }
  async function dial(){
    const task=await api('/phone/start',{number:number.trim(),goal,seconds:120,voice_provider:provider});
    setPhone({status:'preparing',task_id:task.id,voice_provider:provider});
    await openTask(task.id);
    setPhone(await api('/phone'));
  }

  return <section className="panel phonePanel" aria-label="SIM7600 电话语音">
    <div className="phoneHeading">
      <strong>电话语音方案</strong><small>用于实时电话及新任务获授权后的接听、拨号。已有任务沿用原选择。</small>
      <button disabled={loading||testing||busy} onClick={refresh}>{loading?'读取中…':'刷新配置'}</button>
    </div>
    <div className="schemeOptions" role="radiogroup" aria-label="新任务的电话语音方案">
      {options.map(({id,label,detail,ready})=>{
        return <label className={provider===id?'selected':''} key={id}>
          <input type="radio" name="voice_provider" value={id} checked={provider===id}
            disabled={busy||testing||!ready} onChange={()=>{selectProvider(id);setTest(null);}}/>
          <b>{schemeName(id,label)}</b>
          <span className={ready?'ready':''}>{loading?'读取中':ready?'可选':config?'不可用':'状态未知'}</span>
          <small>{loading?'正在读取本机配置…':detail}</small>
        </label>;
      })}
    </div>
    {!loading&&!config&&<p role="alert" className="phoneWarning">无法读取电话配置，请刷新重试。仍可创建普通任务。</p>}
    {provider==='qwen_live'&&<div className="cloudNotice">
      <span>请先取得对方同意，再将通话音频发送至阿里云。连接测试不会拨号，可能产生费用。</span>
      <button disabled={!online||active||loading||testing||busy||!selected?.ready} onClick={testConnection}>{testing?'正在测试…':'测试千问连接'}</button>
      {test&&<span role="status" className={test.ok?'':'phoneWarning'}>{test.message}</span>}
    </div>}
    <details className="phoneControls">
      <summary>SIM7600 实时电话 · {online?(states[phone.status]||phone.status):'等待服务连接'}{phone.task_id&&' · '+schemeName(phone.voice_provider)}</summary>
      <p>仅拨打已授权的号码。接通后自动对话，最长 120 秒。说“停止测试”可结束。{((active?phone.voice_provider:provider)==='legacy')&&'测试音频保存在本机。'}</p>
      <div className="phoneFields">
        <input type="tel" aria-label="测试电话号码" placeholder="输入授权拨打的号码" value={number} onChange={e=>setNumber(e.target.value)} disabled={active}/>
        <input aria-label="电话任务目标" value={goal} onChange={e=>setGoal(e.target.value)} disabled={active}/>
      </div>
      <div className="phoneActions">
        <button className="primary" disabled={!online||busy||active||testing||loading||!selected?.ready||!number.trim()||!goal.trim()} onClick={()=>attempt(dial)}>拨打并开始语音对话</button>
        <button disabled={!active||phone.status==='stopping'} onClick={()=>attempt(async()=>setPhone(await api('/phone/stop',{})))}>挂断电话</button>
        <button disabled={phone.status!=='active'} onClick={()=>attempt(async()=>{await api('/phone/interrupt',{});})}>打断播报</button>
        {phone.task_id&&<button onClick={()=>attempt(()=>openTask(phone.task_id!))}>查看电话转写与事件</button>}
      </div>
      {phone.task_id&&<p>接收 {phone.received_bytes||0} 字节 · 发送 {phone.sent_bytes||0} 字节 · 已识别 {phone.turns||0} 轮 · 首包 {value(phone.first_audio_ms,' ms')} · 打断信号 {value(phone.interruptions,' 次')}{phone.usage_seconds!=null&&' · 服务用量 '+value(phone.usage_seconds,' 秒')}</p>}
      {phone.error&&<p className="phoneWarning" role="alert">{phone.error}</p>}
    </details>
    <Comparison calls={calls} providers={providers} openTask={id=>attempt(()=>openTask(id))}/>
  </section>;
}
