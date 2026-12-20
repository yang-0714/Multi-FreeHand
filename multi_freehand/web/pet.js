'use strict';
const $ = id => document.getElementById(id), q = new URLSearchParams(location.search);
const account = q.get('account') || 'default';
let cid = q.get('conversation') || '', draft = q.has('draft'), snapshot, online = false;
let busy = false, sending = false, changing = false, polling = false, initialized = false, lastReply, signature;
let tier = -1, candidate, lastClip = '', priority = 0, bubbleTimer;
const clipUrls = new Map();
const idle = '待机呼吸休闲', think = '工作状态-思考冒泡', speak = '碎碎念-对屏碎碎念', sleep = '睡觉-循环';
const entries = ['分文不剩','袋空如洗','数金皱眉','钱袋如常','金袋叮当','钱袋满溢'];
const quiet=new Set([idle,'原地重力下蹲压缩','哈欠连天','原地小憩沉眠','打瞌睡被惊醒','东张西望','摇扇纳凉','碎碎念-发呆碎碎念','深度思考碎碎念','照镜子','吃白饭','吃饭团','吃早餐','吃午餐','期待开饭','被落叶淹没','中秋赏月吃月饼','插茱萸赏菊','穿针乞巧','被吓一跳']);
const lively=new Set(['侧身急躁跑','原地左转奔跑','开心小跑','螃蟹走路','原地跳跃抓碎头顶物品','轻快摇摆舞','舞狮头','踢毽子','蓝鲸现世','优雅女仆舞','可爱宅舞','抽陀螺','放烟花','玩水枪','鲸鱼吐泡泡特效','放风筝','蝴蝶蜜蜂环绕头顶开花','骑木马','变鸽子','三球抛接','凭空生花','扑克魔术','动物环绕','吹气球']);
const peak=new Set(['侧身急躁跑','原地跳跃抓碎头顶物品','舞狮头','蓝鲸现世','放烟花','蝴蝶蜜蜂环绕头顶开花']);
const bags=new Map();
function draw(key,names){
  let bag=bags.get(key);
  if(!bag?.length){
    bag=names.filter(n=>clipUrls.has(n));
    for(let i=bag.length-1;i>0;i--){const j=Math.floor(Math.random()*(i+1));[bag[i],bag[j]]=[bag[j],bag[i]]}
    if(bag.length>1 && bag.at(-1)===lastClip)[bag[0],bag[bag.length-1]]=[bag.at(-1),bag[0]];
    bags.set(key,bag);
  }
  return bag.pop();
}
function idlePool(level){
  const regular=[...clipUrls.keys()].filter(n=>!(/^(余额-|工作状态-|点击回应-|睡觉-|碰撞回应-|被鼠标拖拽)/.test(n)) && n!==speak);
  if(level<0)return regular;
  // 安静、日常、活跃三组覆盖相邻档位；同一档位抽完一轮才重复。
  return regular.filter(n=>quiet.has(n)?level<=3:lively.has(n)?level>=4 || (level===3 && !peak.has(n)):
    level===5?!/吃|饭|刷牙/.test(n):
    level>=1 && (level!==1 || /吃|饭|刷牙|碎碎念/.test(n)));
}
// 视频时间（秒）：起步、停步、速度（px/s）、可选的收步起点。右行只镜像视频。
const walks={'侧身急躁跑':[0,9.8,31],'原地左转奔跑':[1.6,5.0,31],'螃蟹走路':[1.4,7.1,17],'开心小跑':[0.65,7.9,24,6.5]};
let walkTier,untilWalk;
function nextIdle(level){
  const pool=idlePool(level);
  if(!window.petWindow || reduce.matches || !$('dock').hidden || holdingPet || !online || level===0)
    return draw(level,pool);
  const moving=(level===1?['螃蟹走路']:level===2?['螃蟹走路','开心小跑']:pool.filter(n=>walks[n])).filter(n=>clipUrls.has(n));
  const resting=pool.filter(n=>!walks[n]);
  if(!moving.length || !resting.length)return draw(level,pool);
  const gap=()=> (level>=4?1:level===1?4:level===2?3:2)+Math.floor(Math.random()*2);
  if(walkTier!==level){walkTier=level;untilWalk=gap()}
  if(untilWalk===0 && !walks[lastClip]){
    untilWalk=gap();
    return draw(`walk:${level}`,moving);
  }
  untilWalk=Math.max(0,untilWalk-1);
  return draw(`rest:${level}`,resting);
}
let walkFrame=0,holdingPet=false;
function stopWalk(){cancelAnimationFrame(walkFrame);walkFrame=0;$('clip').onplaying=null}
function beginWalk(name){
  stopWalk();
  const video=$('clip');video.style.transform='';
  if(!window.petWindow || !walks[name] || reduce.matches || holdingPet || !$('dock').hidden || !online)return;
  const [start,end,speed,brake=end]=walks[name], screen=window.screen;
  const left=window.screenX-(screen.availLeft||0),right=screen.availWidth-left-window.outerWidth;
  const stage=$('stage').getBoundingClientRect(),top=window.screenY+stage.top-(screen.availTop||0)-8;
  const bottom=screen.availHeight-stage.height-16-top;
  function traveled(time){
    const t=Math.max(start,Math.min(time,end));
    if(t<=brake)return (t-start)*speed;
    const slowing=t-brake;
    return ((brake-start)+slowing*(1-slowing/(2*(end-brake))))*speed;
  }
  let distance=traveled(end), dx, dy=0;
  if(name==='开心小跑'){
    const directions=Array.from({length:8},(_,i)=>{
      const x=Math.round(Math.cos(i*Math.PI/4)),y=Math.round(Math.sin(i*Math.PI/4)),length=Math.hypot(x,y);
      const room=Math.min(x?(x>0?right:left)*length:Infinity,y?(y>0?bottom:top)*length:Infinity);
      return {dx:x/length,dy:y/length,room};
    });
    const threshold=Math.min(distance,Math.max(...directions.map(d=>d.room)));
    const choices=directions.filter(d=>d.room>=threshold);
    const choice=choices[Math.floor(Math.random()*choices.length)];
    dx=choice.dx;dy=choice.dy;distance=Math.max(0,Math.min(distance,choice.room));
  }else{
    const side=left>=distance && right>=distance?(Math.random()<.5?-1:1):(right>left?1:-1);
    const angle=(5+Math.random()*13)*Math.PI/180;
    const rise=Math.sin(angle)*distance;
    const vertical=top>=rise && bottom>=rise?(Math.random()<.5?-1:1):(bottom>top?1:-1);
    dx=side*Math.cos(angle);dy=vertical*Math.sin(angle);
    distance=Math.max(0,Math.min(distance,(side>0?right:left)/Math.abs(dx),
      (vertical>0?bottom:top)/Math.abs(dy)));
  }
  if(dx>0)video.style.transform='scaleX(-1)';
  let lastX=0,lastY=0;
  function step(){
    if(!online || document.hidden || !video.isConnected || reduce.matches)return;
    const amount=Math.min(distance,traveled(video.currentTime));
    const x=Math.round(dx*amount),y=Math.round(dy*amount);
    if(x!==lastX || y!==lastY){window.petWindow.walk(x-lastX,y-lastY);lastX=x;lastY=y}
    if(amount<distance && video.currentTime<end)walkFrame=requestAnimationFrame(step);
  }
  video.onplaying=()=>{video.onplaying=null;walkFrame=requestAnimationFrame(step)};
}
const actionLabels = {
  '三球抛接':'Juggling Three Balls','下五子棋':'Playing Gomoku','东张西望':'Looking Around',
  '中秋赏月吃月饼':'Mooncakes Under the Moon','优雅女仆舞':'Elegant Maid Dance',
  '余额-分文不剩':'Balance: Penniless','余额-数金皱眉':'Balance: Worried Counting',
  '余额-袋空如洗':'Balance: Empty Purse','余额-金袋叮当':'Balance: Jingling Coins',
  '余额-钱袋如常':'Balance: Steady Wallet','余额-钱袋满溢':'Balance: Full Wallet',
  '侧身急躁跑':'Frantic Side Run','偷吃零食被抓住':'Caught Snacking','写代码':'Writing Code',
  '写福字':'Writing a Fu Character','凭空生花':'Flowers from Thin Air','动物环绕':'Animals Circling',
  '原地专心玩魔方':'Solving a Rubik\'s Cube','原地小憩沉眠':'Napping in Place','原地左转奔跑':'Running in Place',
  '原地敲击桌面互动':'Tapping the Desk','原地漂浮踏步':'Floating Steps','原地跳跃抓碎头顶物品':'Jumping for a Treat',
  '原地蹲下玩玩具汽车':'Playing with a Toy Car','原地重力下蹲压缩':'Squishing Down','变鸽子':'Turning Into a Dove',
  '可爱宅舞':'Cute Home Dance','吃Token':'Eating Tokens','吃冰淇淋融化':'Melting Ice Cream',
  '吃午餐':'Eating Lunch','吃大闸蟹':'Eating Crab','吃年糕':'Eating Rice Cake','吃早餐':'Eating Breakfast',
  '吃晚餐':'Eating Dinner','吃汤圆':'Eating Tangyuan','吃白饭':'Eating Plain Rice','吃粽子':'Eating Zongzi',
  '吃糖葫芦':'Eating Tanghulu','吃腊八粥':'Eating Laba Porridge','吃西瓜':'Eating Watermelon',
  '吃重阳糕':'Eating Chongyang Cake','吃长寿面':'Eating Longevity Noodles','吃青团':'Eating Qingtuan',
  '吃饭·碗饭':'Eating a Bowl of Rice','吃饭团':'Eating a Rice Ball','吃饺子':'Eating Dumplings',
  '吹气球':'Blowing Up a Balloon','吹笛子':'Playing the Flute','哈欠连天':'Yawning',
  '堆雪人':'Building a Snowman','大口吃零食':'Munching Snacks','女仆屈膝礼仪':'Maid Curtsey',
  '小幅度原地360度旋转展示':'Little 360 Spin','小提琴演奏':'Playing the Violin',
  '工作状态-原地踱步张望':'Working: Pacing and Watching','工作状态-垂头叹气冒汗':'Working: Drooping and Sweating',
  '工作状态-忙碌点按':'Working: Busy Tapping','工作状态-思考冒泡':'Working: Thinking Bubbles',
  '工作状态-清点归档':'Working: Sorting and Archiving','工作状态-雀跃庆祝':'Working: Cheering',
  '开心小跑':'Happy Jog','待机呼吸休闲':'Idle','悠闲哼歌':'Humming','扑克魔术':'Card Trick',
  '打瞌睡被惊醒':'Startled Awake','抽陀螺':'Spinning a Top','拆礼物':'Opening a Gift',
  '插茱萸赏菊':'Chrysanthemum Viewing','摇扇纳凉':'Cooling with a Fan','撸猫':'Petting a Cat',
  '收红包':'Receiving a Red Envelope','放孔明灯':'Floating a Sky Lantern','放河灯':'Floating a River Lantern',
  '放烟花':'Fireworks','放风筝':'Flying a Kite','整体换装试色':'Trying a New Outfit',
  '是啊，吃什么':'What Should We Eat?','晨间刷牙':'Morning Brushing','期待开饭':'Waiting for a Meal',
  '涮火锅':'Hot Pot','深度思考碎碎念':'Deep-Thinking Murmur','点击回应-傲娇生气':'Click: Pouty and Angry',
  '点击回应-元气挥手':'Click: Cheerful Wave','点击回应-害羞惊讶':'Click: Shy and Surprised',
  '点击回应-开心跃动':'Click: Happy Hop','点击回应-挠痒咯咯笑':'Click: Tickled Giggle',
  '照镜子':'Looking in a Mirror','玩水枪':'Water Gun Play','玩游戏气急败坏':'Frustrated Gamer',
  '用鲸鱼尾巴拍打地面':'Tapping Tail on the Floor','睡觉-开始':'Sleep: Falling Asleep',
  '睡觉-循环':'Sleep: Sleeping','睡觉-起来':'Sleep: Waking Up','碎碎念-发呆碎碎念':'Murmur: Daydreaming',
  '碎碎念-对屏碎碎念':'Murmur: Gazing at the Screen','碎碎念-擦桌碎碎念':'Murmur: Wiping the Desk',
  '碰撞回应-眩晕扶额':'Bump: Dizzy Facepalm','穿针乞巧':'Threading a Needle','舞狮头':'Lion Dance',
  '荡秋千':'Swinging','萌化小幽灵':'Cute Ghost','蓝鲸现世':'Blue Whale Appears',
  '蝴蝶蜜蜂环绕头顶开花':'Butterflies and Blossoms','螃蟹走路':'Crab Walk','被吓一跳':'Startled',
  '被落叶淹没':'Buried in Leaves','被鼠标拖拽悬空反馈':'Dragged by Mouse',
  '装点圣诞树':'Decorating a Christmas Tree','讨糖南瓜灯':'Trick-or-Treat Pumpkin',
  '超大伸懒腰':'Big Stretch','踢毽子':'Kicking a Shuttlecock','轻快摇摆舞':'Happy Swing Dance',
  '轻快记录':'Quick Notes','骑木马':'Riding a Rocking Horse','鲸鱼吐泡泡特效':'Whale Bubbles'
};
const reduce = matchMedia('(prefers-reduced-motion: reduce)');
let usePublishedClips=false;
function publishedClip(name){
  return `https://cdn.jsdelivr.net/npm/dsh-pet@0.4.14/assets/webm/${encodeURIComponent(name)}.webm`;
}
function mediaUnavailable(){
  stopWalk();$('pet').classList.remove('has-frame');$('mediaNotice').hidden=false;
}
$('clip').onloadeddata=()=>{$('pet').classList.add('has-frame');$('mediaNotice').hidden=true};
$('clip').onerror=()=>{
  const video=$('clip');
  if(!window.petWindow && location.protocol==='https:' && !usePublishedClips &&
      Object.hasOwn(actionLabels,lastClip)){
    usePublishedClips=true;play(lastClip,priority);return;
  }
  mediaUnavailable();
};
function bucket(r) {return r >= .9 ? 5 : r >= .7 ? 4 : r >= .4 ? 3 : r >= .15 ? 2 : r > 0 ? 1 : 0}
function play(name, rank=0) {
  if(rank < priority) return;
  const src=clipUrls.get(name); if(!src) return;
  const video=$('clip'); priority=rank; lastClip=name;
  video.src=usePublishedClips && Object.hasOwn(actionLabels,name)?publishedClip(name):src; video.muted=true;
  beginWalk(name);
  const requested=video.src;
  if (!reduce.matches) video.play().catch(e=>{if(e.name!=='AbortError' && video.src===requested) mediaUnavailable()});
  else priority=0;
}
function loop() {
  priority=0;
  if(snapshot?.state==='stopped') return play(sleep,5);
  if(busy) return play(draw('working',[...clipUrls.keys()].filter(n=>n.startsWith('工作状态-'))),2);
  play(nextIdle(tier));
}
$('clip').onended=loop; reduce.onchange=()=>{priority=0;loop()};
function energy(s) {
  if(s.state==='stopped') {busy=false;if(lastClip!==sleep) play(sleep,5);tier=-1; candidate=null; return}
  if(lastClip===sleep) priority=0;
  const next=s.balance==null?-1:bucket(s.balance/s.cap);
  if(tier===-1 || next===-1) {const previous=tier;tier=next;candidate=null;if(previous!==next || !lastClip || lastClip===sleep) loop();return}
  if(next===tier) {candidate=null;return}
  if(next!==0 && candidate!==next) {candidate=next;return}
  tier=next;candidate=null;play('余额-'+entries[tier],1);
}
async function api(path,body) {
  const r=await instanceFetch(path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{cache:'no-store'});
  const data=await r.json();if(!r.ok) throw Error(data.error || String(r.status));return data;
}
function links(){
  for(const [key,panel] of [['settings','settings'],['plugins','plugins']]){
    const hash=new URLSearchParams({workspace:'chat'});if(cid)hash.set('conversation',cid);if(panel)hash.set('panel',panel);
    $(key).href=new URL('./#'+hash, location.href).href;
  }
}
function controls(){
  const running=snapshot?.state==='running';
  $('send').disabled=$('text').disabled=!online || !running || sending || changing;
  $('text').placeholder=!online?'Waiting for connection…':!running?'Start the instance to chat':'Message Dafeiyu…';
  $('power').disabled=!online || !snapshot?.controllable || changing;
  $('power').className='menu-row '+(snapshot?.state || '');
  $('power').title=changing?'Switching…':running?'Stop instance':'Start instance';
  $('power').setAttribute('aria-label',$('power').title);
}
const money=n=>'¥'+Number(n).toLocaleString('en-US',{maximumFractionDigits:2});
function petMessage(row){
  const message=document.createElement('article');
  message.className=row.role;
  message.setAttribute('aria-label',row.role==='user'?'You':'Dafeiyu');
  if(row.role==='assistant')message.innerHTML=window.freehandMd.markdown(row.text||'');
  else message.textContent=row.text;
  const status={sending:'Sending',accepted:'Accepted',failed:'Failed'}[row.status];
  if(status){
    const label=document.createElement('small');label.textContent=' · '+status;
    label.title=row.error || '';message.append(label);
  }
  return message;
}
let petHistory=[];
function renderPetMessages(rows=petHistory){
  petHistory=rows;
  const merged=window.chatOutbox.merge(draft?'__draft__':cid,rows), next=JSON.stringify(merged);
  if(signature===next)return;
  const list=$('log'),follow=list.scrollHeight-list.clientHeight-list.scrollTop<12;
  list.replaceChildren(...merged.map(petMessage));
  if(follow)list.scrollTop=list.scrollHeight;
  signature=next;
}
async function poll(){
  if(polling || changing || document.hidden) return;
  polling=true;
  try {
    const s=await api('api/pet/status'); snapshot=s;online=true;
    $('state').textContent=s.state==='running'?'Running':'Stopped';$('state').className='state '+s.state;
    $('metrics').hidden=s.state!=='running';
    const budget=s.balance==null?'—':`${money(s.balance)} / ${money(s.cap)}`;
    const spend=s.spent==null?'—':money(s.spent);
    const partial=s.spent!=null && !s.known;
    $('balance').textContent=budget;$('spent').textContent=spend+(partial?'*':'');
    $('activeCount').textContent=s.active.length;
    for(const [id,tip,label] of [['budgetMetric',s.balance==null?'Budget off':'Balance / limit',s.balance==null?'Budget disabled':`Available / limit: ${budget}`],
      ['spendMetric',partial?'Spent today · partial':'Spent today',`Spent today: ${spend}${partial?' (partial total)':''}`],
      ['count',s.active.length?'Active agents':'All agents idle',s.active.length?`Show active agents: ${s.active.length}`:'All agents idle']]){
      $(id).dataset.tip=tip;$(id).setAttribute('aria-label',label);$(id).tabIndex=0;
    }
    $('count').setAttribute('aria-disabled',String(!s.active.length));
    if(!s.active.length || $('metrics').hidden)setAgentsOpen(false);
    const list=$('agentList'),key=JSON.stringify(s.active);
    if(list.dataset.key!==key){
      list.replaceChildren(...s.active.map(id=>{const li=document.createElement('li');li.textContent=id;return li}));
      list.dataset.key=key;
    }
    $('notice').textContent='';
    energy(s);
    if(!draft && !(sending && !cid)){
      const id=cid;
      const d=await api('api/pet/messages?'+new URLSearchParams({account,conversation:id}));
      if(id!==cid || (sending && !cid))return;
      if(!cid && d.conversationId){cid=d.conversationId;links()}
      const rows=d.messages;
      renderPetMessages(rows);
      const reply=rows.filter(x=>x.role==='assistant').at(-1);
      const working=s.active.includes(d.line) && d.working;
      if(working && !busy)play(think,2);
      busy=working;
      if(reply && initialized && reply.id!==lastReply){
        if($('dock').hidden){
          $('bubble').textContent=reply.text.split('\n')[0];$('bubble').hidden=false;syncHitArea();
          clearTimeout(bubbleTimer);bubbleTimer=setTimeout(hideBubble,8000);
        }
        play(speak,3);
      }
      lastReply=reply?.id;
    }
    initialized=true;
  }catch(e){online=false;setAgentsOpen(false);$('state').textContent='Connection lost';$('state').className='state';$('metrics').hidden=true}
  finally{polling=false;controls()}
}
function panel(id,visible){
  stopWalk();
  $('dock').hidden=!visible;
  if(visible)hideBubble();
  $('dock').inert=!visible;
  $('chat').hidden=!visible;setAgentsOpen(false);
  $('pet').setAttribute('aria-expanded',String(visible));
  syncHitArea();
  if(id==='chat' && visible){
    $('log').scrollTop=$('log').scrollHeight;$('text').focus({preventScroll:true});
  }
}
$('pet').onclick=()=>panel('chat',$('dock').hidden);
if(window.petWindow?.drag){
  const pet=$('pet');
  let press=null, moved=false;
  pet.onpointerdown=e=>{
    if(e.button!==0 || !e.isPrimary)return;
    stopWalk();
    holdingPet=true;press={id:e.pointerId,x:e.screenX,y:e.screenY};moved=false;
    pet.setPointerCapture(e.pointerId);window.petWindow.drag('start');
  };
  pet.onpointermove=e=>{
    if(!press || press.id!==e.pointerId)return;
    const x=e.screenX-press.x,y=e.screenY-press.y;
    if(!moved && Math.hypot(x,y)<5)return;
    moved=true;window.petWindow.drag('move',x,y);
  };
  pet.onpointerup=pet.onlostpointercapture=pet.onpointercancel=e=>{
    if(press?.id===e.pointerId){holdingPet=false;press=null;window.petWindow.drag('end')}
  };
  pet.addEventListener('click',e=>{
    if(moved && e.detail){moved=false;e.stopImmediatePropagation()}
  },true);
}
$('bubble').onclick=()=>panel('chat',true);
function setAgentsOpen(open){$('agents').hidden=!open;$('count').setAttribute('aria-expanded',String(open))}
$('count').onclick=()=>{if($('count').getAttribute('aria-disabled')!=='true')setAgentsOpen($('agents').hidden)};
document.addEventListener('pointerdown',e=>{if(!e.target.closest('.agent-metric'))setAgentsOpen(false)});
document.onkeydown=e=>{
  if(e.key!=='Escape' || e.isComposing || e.keyCode===229)return;
  if(!$('agents').hidden){setAgentsOpen(false);$('count').focus({preventScroll:true})}else panel('',false);
};
$('power').onclick=async()=>{
  const stop=snapshot.state==='running';
  if(stop && snapshot.active.length && !confirm(`There are ${snapshot.active.length} active agents. Stop the entire instance?`))return;
  changing=true;controls();
  try{await api('api/instance/'+(stop?'stop':'start'),{})}
  catch(e){alert(e.message)}finally{changing=false;poll()}
};
document.querySelector('form').onsubmit=async e=>{
  e.preventDefault();const text=$('text').value.trim();if(!text || $('send').disabled)return;
  sending=true;controls();
  const outgoing=window.chatOutbox.begin(draft?'__draft__':cid,text);
  $('text').value='';renderPetMessages();
  $('log').scrollTop=$('log').scrollHeight;
  try{
    const data=await api('api/chat',{text,account,conversationId:cid || undefined,newConversation:draft});
    window.chatOutbox.accept(outgoing,data);
    if(draft || cid!==data.conversationId)petHistory=[];
    cid=data.conversationId;draft=false;q.delete('draft');q.set('conversation',cid);history.replaceState(null,'','?'+q);
    links();play(think,2);
  }catch(e){
    window.chatOutbox.fail(outgoing,e);
    if(!$('text').value)$('text').value=text;
  }finally{renderPetMessages();sending=false;controls();poll()}
};
function hideBubble(){
  clearTimeout(bubbleTimer);$('bubble').hidden=true;syncHitArea();
}
function syncHitArea(){
  const bounds=$('stage').getBoundingClientRect(),hidden=$('dock').hidden;
  const bubble=$('bubble');
  let top=bounds.top,bottom=bounds.bottom;
  if(!bubble.hidden){
    bubble.classList.toggle('below',top<bubble.offsetHeight+4 && innerHeight-bottom>=bubble.offsetHeight+4);
    const preview=bubble.getBoundingClientRect();
    top=Math.min(top,preview.top);bottom=Math.max(bottom,preview.bottom);
  }
  window.petWindow?.hitArea?.(hidden?top:0,hidden?bottom:innerHeight);
}
if(window.petWindow){
  document.body.classList.add('native');
  const main=document.querySelector('main');
  window.petWindow.layout((below,shift)=>{
    document.body.classList.toggle('below',below);
    main.style.transform=`translateY(${shift}px)`;
    syncHitArea();
  });
  // macOS 会把穿透区域的鼠标移动转发回来，进入角色区域后即可恢复交互。
  window.addEventListener('mousemove',()=>{if($('dock').hidden)syncHitArea()});
  new ResizeObserver(()=>{
    const bounds=main.getBoundingClientRect(),height=Math.ceil(bounds.height);
    window.petWindow.resize(height,Math.round($('stage').getBoundingClientRect().height));
    syncHitArea();
  }).observe(main);
}
window.addEventListener('resize',syncHitArea);
$('closePet').onclick=()=>window.close();
function applyPetTheme(theme){
  document.body.dataset.theme=theme;
  const label=theme==='dark'?'Switch to light theme':'Switch to dark theme';
  $('petTheme').title=label;$('petTheme').setAttribute('aria-label',label);
}
let initialTheme;
try{initialTheme=localStorage.getItem('petTheme')}catch{}
applyPetTheme(['light','dark'].includes(initialTheme)?initialTheme:matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light');
$('petTheme').onclick=()=>{
  const theme=document.body.dataset.theme==='dark'?'light':'dark';
  applyPetTheme(theme);
  try{localStorage.setItem('petTheme',theme)}catch{}
};
const grip=$('heightGrip'),minHeight=96,maxHeight=400;
let panelHeight=110,resizePress;
function sizePanel(value,save=false){
  panelHeight=Math.round(Math.max(minHeight,Math.min(maxHeight,value)));
  $('dock').style.setProperty('--panel-height',panelHeight+'px');
  grip.setAttribute('aria-valuenow',panelHeight);
  if(save)try{localStorage.setItem('petPanelHeight',panelHeight)}catch{}
}
grip.setAttribute('aria-valuemin',minHeight);grip.setAttribute('aria-valuemax',maxHeight);
try{sizePanel(Number(localStorage.getItem('petPanelHeight'))||110)}catch{sizePanel(110)}
grip.onpointerdown=e=>{
  if(e.button!==0 || !e.isPrimary)return;
  resizePress={id:e.pointerId,y:e.screenY,height:panelHeight};grip.setPointerCapture(e.pointerId);
};
grip.onpointermove=e=>{if(resizePress?.id===e.pointerId)sizePanel(resizePress.height+resizePress.y-e.screenY)};
grip.onlostpointercapture=()=>{if(resizePress){resizePress=null;sizePanel(panelHeight,true)}};
grip.onkeydown=e=>{
  const target={ArrowUp:panelHeight+12,ArrowDown:panelHeight-12,Home:minHeight,End:maxHeight}[e.key];
  if(target!==undefined){e.preventDefault();sizePanel(target,true)}
};
links();controls();loop();poll();setInterval(poll,2500);window.onfocus=poll;document.addEventListener('visibilitychange',poll);
api('api/pet/actions').then(actions=>{
  actions.forEach(a=>clipUrls.set(a.name,a.url));
  if(clipUrls.size)loop();else mediaUnavailable();
}).catch(mediaUnavailable);
