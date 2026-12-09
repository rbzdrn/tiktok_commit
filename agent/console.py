# -*- coding: utf-8 -*-
"""中控台。一个 HTTP 服务，页面自刷新，不需要前端构建。

版式对齐快手创作者后台的「直播中控」：左侧流量转化/流量分析/违规提醒，
中间直播热度 + 活跃观众动态，右侧礼物记录 + 互动评论。
所有数字都来自弹幕流或页面 DOM，拿不到的显示「—」，不编。
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


# ---------------------------------------------------------------- 页面

PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>直播中控台</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#f4f5f7; --card:#fff; --line:#eceef1; --txt:#1f2329; --sub:#8a919f;
  --weak:#aeb4bf; --red:#fe2c55; --orange:#ff8f1f; --blue:#2f7bff;
  --purple:#8b5cf6; --green:#00b578; --pink:#ff5d6c;
}
body{background:var(--bg);color:var(--txt);font:12px/1.5 -apple-system,"Microsoft YaHei",sans-serif;
  height:100vh;overflow:hidden;display:flex;flex-direction:column}
.top{display:flex;align-items:center;gap:8px;padding:8px 12px;background:#fff;
  border-bottom:1px solid var(--line);flex:0 0 auto}
.brand{font-size:14px;font-weight:600;margin-right:6px}
.chip{font-size:11px;color:var(--sub);background:#f4f5f7;border-radius:12px;padding:2px 9px}
.chip.live{background:rgba(0,181,120,.12);color:var(--green)}
.chip.shadow{background:rgba(139,92,246,.12);color:var(--purple)}
a.chip{text-decoration:none;cursor:pointer}
a.chip:hover{color:var(--blue)}
.grow{flex:1}
button{font-family:inherit;font-size:11px;border:1px solid var(--line);background:#fff;
  color:var(--txt);border-radius:6px;padding:4px 10px;cursor:pointer}
button:hover{border-color:#dfe3e8}
button.warn{color:var(--orange);border-color:rgba(255,143,31,.4)}

/* 三列宽度：右侧评论/礼物要能放长句，206px 连昵称都挤断，加宽到 320px；
   左侧违规提醒也要够宽才看得清哪条被拦，240px。
   中间那列常被压到 700 以下就只剩活跃观众，所以断点提到 1320px。 */
.layout{flex:1;min-height:0;display:grid;gap:10px;padding:10px;
  grid-template-columns:240px minmax(0,1fr) 372px}
@media(max-width:1420px){.layout{grid-template-columns:212px minmax(0,1fr) 320px}}
@media(max-width:1180px){.layout{grid-template-columns:212px minmax(0,1fr)}}
@media(max-width:900px){body{overflow:auto;height:auto}
  .layout{grid-template-columns:1fr;height:auto}}
.col{display:flex;flex-direction:column;gap:10px;min-height:0}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;
  padding:10px;display:flex;flex-direction:column;min-height:0}
.card.flex{flex:1}
.chd{display:flex;align-items:center;gap:6px;margin-bottom:8px;flex:0 0 auto}
.chd h3{font-size:13px;font-weight:600}
.cnt{font-size:11px;color:var(--weak);font-weight:400}
.pill{font-size:10px;color:var(--blue);background:rgba(47,123,255,.1);
  border-radius:9px;padding:1px 7px}
.link{font-size:11px;color:var(--sub);background:none;border:0;padding:0;cursor:pointer}
.link:hover{color:var(--blue)}
.tabs{display:flex;gap:2px;margin-left:auto;background:#f4f5f7;border-radius:6px;padding:2px}
.tab{border:0;background:none;color:var(--sub);padding:2px 8px;border-radius:4px;font-size:11px}
.tab.on{background:#fff;color:var(--txt);box-shadow:0 1px 2px rgba(0,0,0,.06)}
.empty{color:var(--weak);font-size:12px;text-align:center;padding:22px 0}

/* 左：流量转化 */
.conv{display:flex;flex-direction:column;gap:10px;padding:2px 0 4px}
.crow{display:flex;align-items:center;gap:6px}
.cl{flex:1;color:var(--sub)}
.ck{color:var(--weak);font-size:11px}
.crow b{font-size:15px;font-weight:600;font-variant-numeric:tabular-nums}
.note{font-size:10px;color:var(--weak);margin-top:2px}

/* 左：违规提醒 —— 被拦的弹幕要能一眼看完（哪个词、谁说的），
   所以让这张卡吃掉左列剩余高度，列表不再限 96px。 */
#vioCard{flex:1;min-height:150px}
/* 左：评论情感 */
#sentCard{flex:0 0 auto}
.sent-row{display:flex;gap:6px;margin-bottom:8px}
.sent-cell{flex:1;background:#fafbfc;border:1px solid var(--line);border-radius:8px;
  padding:6px 4px;text-align:center;display:flex;flex-direction:column;gap:1px}
.sent-cell b{font-size:16px;font-weight:600;font-variant-numeric:tabular-nums}
.sent-cell span{font-size:10px;color:var(--sub)}
.sent-cell b.sp{color:var(--green)}
.sent-cell b.sn{color:var(--red)}
.sent-blocks{display:flex;flex-direction:column;gap:6px}
.sbt{font-size:11px;color:var(--sub);margin-bottom:2px}
.slist{background:#fafbfc;border-radius:6px;padding:5px 7px;display:flex;
  flex-direction:column;gap:3px}
.slist .si{font-size:11.5px;color:#3f4753;line-height:1.45;word-break:break-word}
.slist .empty{padding:6px 0;font-size:11px}
/* 左：流量分析 */
.dough{flex:0 0 128px;display:flex;align-items:center;justify-content:center}
.dough canvas{width:118px;height:118px}
.legend{display:flex;flex-direction:column;gap:5px}
.lg{display:flex;align-items:center;gap:6px;font-size:11px;color:var(--sub)}
.lg i{width:7px;height:7px;border-radius:2px;flex:0 0 auto}
.lg b{margin-left:auto;color:var(--txt);font-weight:500;font-variant-numeric:tabular-nums}

/* 中：直播热度 */
.heat{flex:1.25}
.heat-body{display:flex;gap:12px;flex:0 0 auto}
.thumb{width:126px;height:150px;border-radius:8px;flex:0 0 auto;position:relative;
  background:linear-gradient(160deg,#4a2c33,#2a2024 60%,#1d1a1c);
  display:flex;align-items:center;justify-content:center;overflow:hidden}
.thumb span{color:rgba(255,255,255,.72);font-size:11px;text-align:center;padding:0 10px}
.thumb.live::before{content:"";position:absolute;inset:0;
  background:radial-gradient(circle at 30% 25%,rgba(255,120,90,.5),transparent 60%)}
.metrics{flex:1;display:grid;grid-template-columns:repeat(4,1fr);gap:6px 10px;align-content:start}
.mcell{display:flex;flex-direction:column;gap:2px;min-width:0}
.ml{font-size:11px;color:var(--sub);white-space:nowrap}
.mcell b{font-size:17px;font-weight:600;font-variant-numeric:tabular-nums;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mcell b.na{color:var(--weak);font-size:15px;font-weight:400}
.trend-hd{display:flex;align-items:center;gap:4px;font-size:12px;color:var(--txt);
  margin:10px 0 4px;cursor:pointer;user-select:none}
.chev{color:var(--weak);font-size:11px}
.trend-wrap{flex:1;min-height:70px}
.trend-wrap canvas{width:100%;height:100%;display:block}
.trend-wrap.off{display:none}

/* 中：活跃观众动态 —— 只是辅助面板，别占掉半个屏幕，给个上限 */
.active{flex:0 1 auto;max-height:23vh;min-height:110px}
.desc{font-size:11px;color:var(--sub);margin-bottom:8px}
.lrow{display:flex;gap:6px;font-size:11px;color:var(--sub);margin-bottom:6px;line-height:1.4}
.lrow em{font-style:normal;flex:0 0 auto}
.tg{font-size:10px;border-radius:3px;padding:0 5px;flex:0 0 auto;line-height:16px}
.tg.ok{background:rgba(0,181,120,.12);color:var(--green)}
.tg.blue{background:rgba(47,123,255,.12);color:var(--blue)}
.tg.warn{background:rgba(255,143,31,.14);color:var(--orange)}
.tg.pink{background:rgba(254,44,85,.1);color:var(--red)}
.tg.dim{background:#f1f2f4;color:var(--weak)}
.list{overflow-y:auto;min-height:0;display:flex;flex-direction:column;gap:0}
.list::-webkit-scrollbar{width:4px}
.list::-webkit-scrollbar-thumb{background:#dfe3e8;border-radius:2px}
.list.short{flex:1;max-height:180px}
.urow{display:flex;align-items:center;gap:6px;padding:5px 0;border-bottom:1px dashed #f0f2f5}
.urow:last-child{border-bottom:0}
.uname{max-width:96px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#3a4048}
.udesc{color:var(--weak);font-size:10.5px;margin-left:auto;white-space:nowrap}

/* 右：礼物 / 评论 */
/* 评论是这一屏最该看清的东西（每条都是要回或已回的话术），
   所以评论卡给 1.6 份高度、礼物卡 1 份；礼物多了自己滚。 */
#giftCard{flex:1}
#cmtCard{flex:1.6}
.gitem{display:flex;gap:6px;padding:6px 0;border-bottom:1px dashed #f0f2f5;font-size:11px}
.gitem:last-child{border-bottom:0}
.gn{color:#3a4048;flex:0 0 auto;max-width:78px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gt{color:var(--sub);flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gm{color:var(--weak);flex:0 0 auto}
.citem{padding:7px 0;border-bottom:1px dashed #f0f2f5;font-size:12px;line-height:1.55}
.citem:last-child{border-bottom:0}
.crow2{display:flex;gap:6px;align-items:baseline}
.cn{color:#3a4048;max-width:96px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:0 0 auto}
.ct{color:#3f4753;word-break:break-word;flex:1}
.crep{color:#0a8f5e;margin-top:4px;font-size:11.5px;padding-left:7px;
  border-left:2px solid rgba(0,181,120,.35);word-break:break-word;background:rgba(0,181,120,.05);
  border-radius:0 4px 4px 0;padding-top:3px;padding-bottom:3px}
.vitem{padding:6px 0;font-size:11.5px;border-bottom:1px dashed #f0f2f5;
  word-break:break-word;line-height:1.5;display:flex;flex-direction:column;gap:2px}
.vn{color:var(--red);font-weight:600}
.vt{color:#5a626d}
.vw{color:var(--orange);font-size:10.5px}
</style>
</head>
<body>

<div class="top">
  <span class="brand">直播中控台</span>
  <span class="chip" id="room">房间 —</span>
  <span class="chip" id="mode">—</span>
  <span class="chip" id="uptime">0s</span>
  <span class="grow"></span>
  <span class="chip" id="conn">连接中</span>
  <a class="chip" href="/products" target="_blank" title="查看直播间商品列表">商品列表</a>
  <a class="chip" href="/audit.csv" download title="下载本场审计 CSV">导出审计</a>
  <button id="pause" class="warn">暂停接管</button>
</div>

<div class="layout">

  <aside class="col">
    <section class="card">
      <div class="chd"><h3>流量转化</h3>
        <div class="tabs" id="trTabs">
          <button class="tab on" data-v="min">1分钟</button>
          <button class="tab" data-v="all">累计</button>
        </div>
      </div>
      <div class="conv">
        <div class="crow"><span class="cl">在线</span><span class="ck">在线人数</span><b id="cv1">—</b></div>
        <div class="crow"><span class="cl">发言</span><span class="ck">发言率</span><b id="cv2">—</b></div>
        <div class="crow"><span class="cl">停留</span><span class="ck">停留率*</span><b id="cv3">—</b></div>
      </div>
      <div class="note">* 停留用会话跨度代理，非真实停留时长</div>
    </section>

    <section class="card">
      <div class="chd"><h3>流量分析</h3>
        <div class="tabs" id="flTabs">
          <button class="tab on" data-v="aud">观众占比</button>
          <button class="tab" data-v="rev">礼物占比</button>
        </div>
      </div>
      <div class="dough"><canvas id="dough" width="118" height="118"></canvas></div>
      <div class="legend" id="dlegend"></div>
    </section>

    <section class="card" id="sentCard">
      <div class="chd"><h3>评论情感</h3><span class="cnt" id="sentUpd"></span></div>
      <div class="sent-row">
        <div class="sent-cell"><b class="sp" id="sentPos">0</b><span>点赞</span></div>
        <div class="sent-cell"><b id="sentNeu">0</b><span>中性</span></div>
        <div class="sent-cell"><b class="sn" id="sentNeg">0</b><span>差评</span></div>
      </div>
      <div class="sent-blocks">
        <div class="sent-block">
          <div class="sbt">好评总结</div>
          <div class="slist" id="sentPosList"><div class="empty">暂无</div></div>
        </div>
        <div class="sent-block">
          <div class="sbt">差评总结</div>
          <div class="slist" id="sentNegList"><div class="empty">暂无</div></div>
        </div>
      </div>
    </section>

    <section class="card" id="vioCard">
      <div class="chd"><h3>违规提醒 <span class="cnt" id="vioCnt">(0)</span></h3></div>
      <div class="list grow" id="vio"><div class="empty">暂无提醒</div></div>
    </section>
  </aside>

  <main class="col">
    <section class="card heat">
      <div class="chd"><h3>直播热度</h3><span class="grow"></span>
        <button class="link" id="heatInfo">设置</button></div>
      <div class="heat-body">
        <div class="thumb" id="thumb"><span id="thumbTxt">当前未开播</span></div>
        <div class="metrics">
          <div class="mcell"><span class="ml">在线人数</span><b id="m1">—</b></div>
          <div class="mcell"><span class="ml">收获音浪</span><b id="m2" class="na">—</b></div>
          <div class="mcell"><span class="ml">送礼人数</span><b id="m3">—</b></div>
          <div class="mcell"><span class="ml">新增粉丝</span><b id="m4" class="na">—</b></div>
          <div class="mcell"><span class="ml">评论人数</span><b id="m5">—</b></div>
          <div class="mcell"><span class="ml">点赞次数</span><b id="m6">—</b></div>
          <div class="mcell"><span class="ml">分享次数</span><b id="m7">—</b></div>
          <div class="mcell"><span class="ml">加粉丝团</span><b id="m8" class="na">—</b></div>
        </div>
      </div>
      <div class="trend-hd" id="trendHd">直播趋势图 <span class="chev" id="chev">⌃</span></div>
      <div class="trend-wrap" id="trendWrap"><canvas id="trend"></canvas></div>
    </section>

    <section class="card active">
      <div class="chd"><h3>活跃观众动态</h3><span class="pill">在线观众</span>
        <span class="grow"></span><button class="link">设置提醒规则</button></div>
      <div class="desc">开播后展示活跃观众动态。以下标签由弹幕流估算，不是平台官方口径：</div>
      <div class="lrow"><em class="tg ok">铁粉</em><span>互动 ≥5 次且跨度 ≥1 分钟。</span></div>
      <div class="lrow"><em class="tg blue">活跃</em><span>最近 2 分钟内发过言。</span></div>
      <div class="lrow"><em class="tg warn">即将流失</em><span>2–10 分钟前发过言，之后没再出现。</span></div>
      <div class="lrow"><em class="tg dim">沉默</em><span>超过 10 分钟没说话。</span></div>
      <div class="list grow" id="actives" style="margin-top:4px"><div class="empty">开播后可查看</div></div>
    </section>
  </main>

  <aside class="col">
    <section class="card" id="giftCard">
      <div class="chd"><h3>礼物记录</h3>
        <div class="tabs" id="giftTabs">
          <button class="tab on" data-v="user">送礼对象</button>
          <button class="tab" data-v="tip">打赏</button>
        </div>
      </div>
      <div class="list grow" id="gifts"><div class="empty">开播后可查看</div></div>
    </section>
    <section class="card" id="cmtCard">
      <div class="chd"><h3>互动评论</h3><span class="cnt" id="cmtCnt"></span>
        <span class="grow"></span><button class="link">设置</button></div>
      <div class="list grow" id="comments"><div class="empty">开播后可查看</div></div>
    </section>
  </aside>

</div>

<script>
const $ = id => document.getElementById(id);
const MODE_CN = {shadow:'只读模式', dry_run:'演练模式', live:'真实发送'};
const st = {tr:'min', fl:'aud', gift:'user', trend:true};
let last = null;

function fmt(n){
  if(n===null||n===undefined||Number.isNaN(n)) return '—';
  n = Number(n);
  if(n>=1e8) return (n/1e8).toFixed(1)+'亿';
  if(n>=1e4) return (n/1e4).toFixed(1)+'万';
  return String(n);
}
function pct(a,b){ return (!b||b<=0) ? '—' : (a/b*100).toFixed(1)+'%'; }
function esc(s){ return (s===null||s===undefined?'':String(s))
  .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
const _html = {};
// 列表内容没变就不重写 DOM，滚动位置也不动，避免看起来像整页在刷新
function setHTML(id, html){
  if(_html[id] === html) return;
  _html[id] = html;
  const el = $(id), top = el.scrollTop;
  el.innerHTML = html;
  el.scrollTop = top;
}
function dur(s){ s=Math.floor(s||0);
  if(s<60) return s+'s'; if(s<3600) return Math.floor(s/60)+'m';
  return Math.floor(s/3600)+'h'+Math.floor(s%3600/60)+'m'; }

async function tick(){
  try{
    const r = await fetch('/api/state',{cache:'no-store'});
    const d = await r.json();
    last = d; render(d);
    $('conn').textContent='已连接'; $('conn').className='chip live';
  }catch(e){
    $('conn').textContent='连接断开'; $('conn').className='chip';
  }
}

function render(d){
  const s = d.summary||{}, live = (d.stats||{}).live||{}, act = d.activity||{};
  const mn = act.minute||{}, tt = act.totals||{};
  $('room').textContent = '房间 ' + (d.room_id||'—').split('/').pop();
  $('mode').textContent = MODE_CN[d.send_mode]||'—';
  $('mode').className = 'chip ' + (d.send_mode==='live'?'live':(d.send_mode==='shadow'?'shadow':''));
  $('uptime').textContent = '运行 ' + dur(s.uptime_s);
  $('pause').textContent = d.paused ? '恢复自动' : '暂停接管';
  $('pause').className = d.paused ? '' : 'warn';

  // ---- 直播热度
  const online = live.online;
  $('m1').textContent = fmt(online);
  $('m3').textContent = fmt(tt.gift_users||0) || '—';
  $('m5').textContent = fmt(tt.chat_users||0) || '—';
  $('m6').textContent = live.likes!==null&&live.likes!==undefined ? fmt(live.likes) : fmt(tt.like||0);
  $('m7').textContent = tt.share ? fmt(tt.share) : '—';
  const notLive = (online===null||online===undefined) && !(mn.chat||0) && !(tt.chat||0);
  const liveNow = !notLive;
  const emptyGift = liveNow ? '暂无礼物' : '开播后可查看';
  const emptyCmt = liveNow ? '暂无评论' : '开播后可查看';
  const emptyAct = liveNow ? '暂无活跃观众' : '开播后可查看';
  $('thumb').className = 'thumb' + (notLive?'':' live');
  $('thumbTxt').textContent = notLive ? '当前未开播 / 未取到画面' : '实时画面';

  drawTrend(d.trend, (d.stats||{}).online_series||[]);

  // ---- 流量转化（快手不上报曝光/进场，用在线人数做分母，能不编就不编）
  const chatU = st.tr==='min' ? (mn.chat_users||0) : (tt.chat_users||0);
  $('cv1').textContent = fmt(online);
  $('cv2').textContent = pct(chatU, online);
  const us = act.active_users||[];
  const stayed = us.filter(u=>u.span_s>=60).length;
  $('cv3').textContent = us.length ? pct(stayed, us.length) : '—';

  // ---- 流量分析
  drawDough(act);

  // ---- 活跃观众
  setHTML('actives', us.length ? us.map(u=>    `<div class="urow"><span class="uname">${esc(u.nick)}</span>
      <span class="tg ${u.level}">${u.tag}</span>
      <span class="udesc">互动 ${u.count} 次 · ${u.ago_s}s 前</span></div>`).join('')
    : `<div class="empty">${emptyAct}</div>`);

  // ---- 违规
  const vs = act.violations||[];
  $('vioCnt').textContent = '(' + vs.length + ')';
  setHTML('vio', vs.length ? vs.map(v=>
    `<div class="vitem"><span class="vn">${esc(v.nick)}</span>
      <span class="vt">${esc(v.text)}</span>
      ${v.why?`<span class="vw">${esc(v.why)}</span>`:''}</div>`).join('')
    : '<div class="empty">暂无提醒</div>');

  // ---- 评论情感
  const se = d.sentiment||{}, sc = se.counts||{};
  $('sentPos').textContent = fmt(sc.positive||0);
  $('sentNeu').textContent = fmt(sc.neutral||0);
  $('sentNeg').textContent = fmt(sc.negative||0);
  $('sentUpd').textContent = se.updated ? '更新 ' + se.updated : '';
  const posSum = se.positive_summary||[], negSum = se.negative_summary||[];
  setHTML('sentPosList', posSum.length ? posSum.map(x=>
    `<div class="si">${esc(x)}</div>`).join('')
    : '<div class="empty">暂无</div>');
  setHTML('sentNegList', negSum.length ? negSum.map(x=>
    `<div class="si">${esc(x)}</div>`).join('')
    : '<div class="empty">暂无</div>');

  // ---- 礼物
  const gifts = act.gifts||[], rank = act.gift_rank||[];
  if(st.gift==='user'){
    setHTML('gifts', rank.length ? rank.map(g=>
      `<div class="gitem"><span class="gn">${esc(g.nick)}</span>
        <span class="gt">送礼</span><span class="gm">×${g.count}</span></div>`).join('')
      : `<div class="empty">${emptyGift}</div>`);
  }else{
    setHTML('gifts', gifts.length ? gifts.map(g=>
      `<div class="gitem"><span class="gn">${esc(g.nick)}</span>
        <span class="gt">${esc(g.gift)}</span><span class="gm">${esc(g.ts)}</span></div>`).join('')
      : `<div class="empty">${emptyGift}</div>`);
  }

  // ---- 评论：优先用原始弹幕流（收到即显示），回复稍后补到同一条上
  const cs = (d.feed && d.feed.length) ? d.feed : (act.comments||[]);
  const replied = cs.filter(c=>c.reply).length;
  $('cmtCnt').textContent = cs.length ? `(${cs.length} 条 · 已回 ${replied})` : '';
  setHTML('comments', cs.length ? cs.map(c=>
    `<div class="citem"><div class="crow2"><span class="cn">${esc(c.nick)}</span>
      <span class="ct">${esc(c.text)}</span></div>
      ${c.reply?`<div class="crep">↳ ${esc(c.reply)}</div>`:''}</div>`).join('')
    : `<div class="empty">${emptyCmt}</div>`);
}

// ---------------- 趋势
function drawTrend(t, onlineSeries){
  const cv = $('trend');
  if(!cv || $('trendWrap').classList.contains('off')) return;
  fit(cv);
  const ctx = cv.getContext('2d'), W = cv.clientWidth, H = cv.clientHeight;
  ctx.clearRect(0,0,W,H);
  if(!t || !t.labels || !t.labels.length){
    ctx.fillStyle='#aeb4bf'; ctx.font='12px sans-serif'; ctx.textAlign='center';
    ctx.fillText('暂无数据', W/2, H/2); return;
  }
  const P = {l:26,r:6,t:6,b:16}, iw = W-P.l-P.r, ih = H-P.t-P.b;
  const n = t.labels.length;
  const mx = Math.max(4, ...t.msgs, ...(t.enters||[]));
  const X = i => P.l + (n<=1?0:iw*i/(n-1));
  const Y = v => P.t + ih*(1-(v/mx));

  ctx.strokeStyle='#f0f2f5'; ctx.lineWidth=1;
  ctx.fillStyle='#b7bdc7'; ctx.font='9px sans-serif'; ctx.textAlign='right';
  for(let i=0;i<=3;i++){
    const y = P.t + ih*i/3;
    ctx.beginPath(); ctx.moveTo(P.l,y); ctx.lineTo(W-P.r,y); ctx.stroke();
    ctx.fillText(String(Math.round(mx*(1-i/3))), P.l-4, y+3);
  }
  // 弹幕面积
  ctx.beginPath(); ctx.moveTo(X(0), P.t+ih);
  t.msgs.forEach((v,i)=>ctx.lineTo(X(i), Y(v)));
  ctx.lineTo(X(n-1), P.t+ih); ctx.closePath();
  const g = ctx.createLinearGradient(0,P.t,0,P.t+ih);
  g.addColorStop(0,'rgba(254,44,85,.18)'); g.addColorStop(1,'rgba(254,44,85,0)');
  ctx.fillStyle=g; ctx.fill();
  line(ctx, t.msgs, X, Y, '#fe2c55', 1.4);
  if(t.enters && t.enters.some(v=>v>0)) line(ctx, t.enters, X, Y, '#c9ced6', 1);
  if(onlineSeries && onlineSeries.length>1){
    const vals = onlineSeries.map(p=>p[1]);
    const lo = Math.min(...vals), hi = Math.max(...vals), rng = Math.max(1, hi-lo);
    const m = vals.length;
    ctx.setLineDash([3,3]); ctx.strokeStyle='rgba(47,123,255,.6)'; ctx.lineWidth=1;
    ctx.beginPath();
    vals.forEach((v,i)=>{
      const x = P.l + iw*i/(m-1), y = P.t + ih*(1-(v-lo)/rng);
      i ? ctx.lineTo(x,y) : ctx.moveTo(x,y);
    });
    ctx.stroke(); ctx.setLineDash([]);
  }

  ctx.fillStyle='#b7bdc7'; ctx.textAlign='center';
  const steps = Math.min(5, n);
  for(let i=0;i<steps;i++){
    const idx = Math.round(i*(n-1)/Math.max(1,steps-1));
    ctx.fillText(t.labels[idx].slice(3,8), X(idx), H-3);
  }
  ctx.textAlign='left'; ctx.fillStyle='#fe2c55';
  ctx.fillRect(P.l+2, P.t-1, 8, 2);
  ctx.fillStyle='#8a919f'; ctx.font='9px sans-serif';
  ctx.fillText('弹幕', P.l+13, P.t+3);
  if(t.enters && t.enters.some(v=>v>0)){
    ctx.fillStyle='#c9ced6'; ctx.fillRect(P.l+44, P.t-1, 8, 2);
    ctx.fillStyle='#8a919f'; ctx.fillText('进场', P.l+55, P.t+3);
  }
  if(onlineSeries && onlineSeries.length>1){
    ctx.fillStyle='#2f7bff'; ctx.fillRect(P.l+86, P.t-1, 8, 2);
    ctx.fillStyle='#8a919f'; ctx.fillText('在线(相对)', P.l+97, P.t+3);
  }
}
function line(ctx, arr, X, Y, color, w){
  ctx.strokeStyle=color; ctx.lineWidth=w; ctx.beginPath();
  arr.forEach((v,i)=>{ i?ctx.lineTo(X(i),Y(v)):ctx.moveTo(X(i),Y(v)); });
  ctx.stroke();
}

// ---------------- 环图
const COLORS = ['#ff8f1f','#2f7bff','#8b5cf6','#00b578','#ff5d6c','#c9ced6'];
function drawDough(act){
  const cv = $('dough'), ctx = cv.getContext('2d');
  const W = cv.width, H = cv.height;
  ctx.clearRect(0,0,W,H);
  let entries = [];
  if(st.fl==='aud'){
    const tt = act.totals||{};
    entries = [
      ['发言用户', tt.chat_users||0],
      ['送礼用户', tt.gift_users||0],
      ['点赞', tt.like||0],
      ['进场', tt.enter||0],
    ];
  }else{
    entries = (act.gift_rank||[]).slice(0,5).map(g=>[g.nick, g.count]);
  }
  entries = entries.filter(([,v])=>v>0);
  const total = entries.reduce((a,[,v])=>a+v,0);
  const cx=W/2, cy=H/2, R=52, r=34;
  if(!total){
    ctx.beginPath(); ctx.arc(cx,cy,(R+r)/2,0,Math.PI*2);
    ctx.lineWidth=R-r; ctx.strokeStyle='#eef0f3'; ctx.stroke();
    $('dlegend').innerHTML = '<div class="lg">暂无数据</div>';
    return;
  }
  let a = -Math.PI/2;
  entries.forEach(([k,v],i)=>{
    const ang = v/total*Math.PI*2;
    ctx.beginPath(); ctx.arc(cx,cy,R,a,a+ang); ctx.arc(cx,cy,r,a+ang,a,true);
    ctx.closePath(); ctx.fillStyle = COLORS[i%COLORS.length]; ctx.fill();
    a += ang;
  });
  $('dlegend').innerHTML = entries.map(([k,v],i)=>
    `<div class="lg"><i style="background:${COLORS[i%COLORS.length]}"></i>${esc(k)}
      <b>${(v/total*100).toFixed(0)}%</b></div>`).join('');
}

function fit(cv){
  const dpr = window.devicePixelRatio||1;
  const w = cv.clientWidth, h = cv.clientHeight;
  if(cv.width!==Math.round(w*dpr) || cv.height!==Math.round(h*dpr)){
    cv.width=Math.round(w*dpr); cv.height=Math.round(h*dpr);
    cv.getContext('2d').setTransform(dpr,0,0,dpr,0,0);
  }
}

// ---------------- 交互
function bindTabs(id, key){
  $(id).addEventListener('click', e=>{
    const b = e.target.closest('.tab'); if(!b) return;
    st[key] = b.dataset.v;
    [...$(id).children].forEach(x=>x.classList.toggle('on', x===b));
    if(last) render(last);
  });
}
bindTabs('trTabs','tr'); bindTabs('flTabs','fl'); bindTabs('giftTabs','gift');

$('trendHd').onclick = ()=>{
  st.trend = !st.trend;
  $('trendWrap').classList.toggle('off', !st.trend);
  $('chev').textContent = st.trend ? '⌃' : '⌄';
  if(last) render(last);
};
$('pause').onclick = async ()=>{
  await fetch('/api/control',{method:'POST',headers:{'Content-Type':'application/json'},
    body: JSON.stringify({paused: !(last&&last.paused)})});
  tick();
};
$('heatInfo').onclick = ()=>{
  alert('在线人数/点赞来自页面；送礼人数、评论人数、分享次数来自弹幕流；\n'
      + '收获音浪、新增粉丝、加粉丝团平台未提供，显示为「—」。');
};

tick();
setInterval(tick, 700);
window.addEventListener('resize', ()=>{ if(last) render(last); });
</script>
</body>
</html>
"""


PRODUCTS_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>直播间商品列表</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#f4f5f7; --card:#fff; --line:#eceef1; --txt:#1f2329; --sub:#8a919f;
  --weak:#aeb4bf; --red:#fe2c55; --orange:#ff8f1f; --blue:#2f7bff;
  --green:#00b578; --purple:#8b5cf6;
}
body{background:var(--bg);color:var(--txt);min-height:100vh;
  font:13px/1.55 -apple-system,"Microsoft YaHei",sans-serif}
.top{display:flex;align-items:center;gap:8px;padding:9px 14px;background:#fff;
  border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
.brand{font-size:14px;font-weight:600;margin-right:4px}
.chip{font-size:11px;color:var(--sub);background:#f4f5f7;border-radius:12px;padding:2px 9px}
.chip.green{background:rgba(0,181,120,.12);color:var(--green)}
.grow{flex:1}
a.chip{text-decoration:none;cursor:pointer}
a.chip:hover{color:var(--blue)}
button{font-family:inherit;font-size:11px;border:1px solid var(--line);background:#fff;
  color:var(--txt);border-radius:6px;padding:4px 12px;cursor:pointer}
button:hover{border-color:#dfe3e8;color:var(--blue)}
.wrap{max-width:1320px;margin:0 auto;padding:14px}
.meta{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;
  overflow:hidden;display:flex;flex-direction:column}
.cover{height:220px;background:#f4f5f7;display:flex;align-items:center;justify-content:center}
.cover img{width:100%;height:100%;object-fit:cover;display:block}
.cover span{color:var(--weak);font-size:11px}
.body{padding:12px;display:flex;flex-direction:column;gap:10px;flex:1}
.title{font-size:13px;font-weight:600;line-height:1.45;min-height:38px;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.prow{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
.price{color:var(--red);font-size:21px;font-weight:700}
.price small{font-size:11px;font-weight:400;color:var(--sub);margin-left:4px}
.tags{display:flex;gap:6px;flex-wrap:wrap}
.tag{font-size:10.5px;border-radius:9px;padding:1px 8px;background:#f4f5f7;color:var(--sub)}
.tag.ok{background:rgba(0,181,120,.12);color:var(--green)}
.tag.blue{background:rgba(47,123,255,.1);color:var(--blue)}
.tag.warn{background:rgba(255,143,31,.12);color:var(--orange)}
.hls{display:flex;flex-wrap:wrap;gap:5px}
.hl{font-size:10.5px;color:#5a626d;background:#f7f8fa;border:1px solid #f0f2f5;
  border-radius:4px;padding:1px 6px}
.foot{margin-top:auto;display:flex;align-items:center;gap:8px;
  border-top:1px solid var(--line);padding-top:9px}
.pid{font-size:10px;color:var(--weak);word-break:break-all;flex:1}
.btn{display:inline-block;text-decoration:none;font-size:11px;color:var(--red);
  border:1px solid rgba(254,44,85,.35);border-radius:6px;padding:3px 10px;white-space:nowrap}
.btn:hover{background:rgba(254,44,85,.06)}
.empty{background:#fff;border:1px dashed var(--line);border-radius:12px;
  padding:44px 16px;text-align:center;color:var(--weak)}
.note{margin-top:12px;font-size:11px;color:var(--weak)}
@media(max-width:640px){.grid{grid-template-columns:1fr}.cover{height:260px}}
</style>
</head>
<body>

<div class="top">
  <span class="brand">商品列表</span>
  <span class="chip" id="anchor">—</span>
  <span class="chip" id="room">—</span>
  <span class="grow"></span>
  <span class="chip" id="updated">—</span>
  <a class="chip" href="/">返回中控台</a>
  <button id="refresh">刷新</button>
</div>

<div class="wrap">
  <div class="meta">
    <span class="chip green" id="count">0 个商品</span>
    <span class="chip" id="shop">—</span>
    <span class="chip" id="source">—</span>
  </div>
  <div class="grid" id="grid"></div>
  <div class="empty" id="empty" hidden>还没有商品数据</div>
  <div class="note">数据来自抖音直播商品接口快照；库存数字平台未返回，故显示「库存未返回」。</div>
</div>

<script>
const $ = id => document.getElementById(id);
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

function card(p){
  const price = p.price_text || (p.price != null ? '¥' + Number(p.price).toFixed(2) : '—');
  const ok = p.in_stock && p.can_sold;
  const status = p.status_text || (ok ? '有货可售' : '不可售');
  const stock = p.stock_num == null ? '库存未返回' : ('库存 ' + p.stock_num);
  const services = (p.service || []).map(s => `<span class="tag blue">${esc(s)}</span>`).join('');
  const hls = (p.highlights || []).map(s => `<span class="hl">${esc(s)}</span>`).join('');
  const cover = p.cover
    ? `<img src="${esc(p.cover)}" loading="lazy" referrerpolicy="no-referrer"
         onerror="this.style.display='none';this.parentElement.innerHTML='<span>图片加载失败</span>'">`
    : '<span>暂无主图</span>';
  const link = p.detail_url
    ? `<a class="btn" href="${esc(p.detail_url)}" target="_blank" rel="noreferrer">查看商品</a>`
    : '';
  return `<article class="card">
    <div class="cover">${cover}</div>
    <div class="body">
      <div class="title" title="${esc(p.title)}">${esc(p.title)}</div>
      <div class="prow"><span class="price">${esc(price)}</span>
        <span class="tag ${ok ? 'ok' : 'warn'}">${esc(status)}</span>
        <span class="tag">${esc(stock)}</span></div>
      <div class="tags">${services}</div>
      <div class="hls">${hls}</div>
      <div class="foot"><span class="pid">ID ${esc(p.product_id)}</span>${link}</div>
    </div>
  </article>`;
}

async function load(){
  try{
    const r = await fetch('/api/products', {cache:'no-store'});
    const d = await r.json();
    const list = d.products || [];
    $('count').textContent = list.length + ' 个商品';
    $('anchor').textContent = d.anchor || '—';
    $('room').textContent = d.room_id ? '房间 ' + d.room_id : '—';
    $('shop').textContent = d.shop_id ? ('店铺 ' + d.shop_id) : '—';
    $('source').textContent = d.source || '—';
    $('updated').textContent = d.updated ? ('更新于 ' + d.updated) : '—';
    $('grid').innerHTML = list.map(card).join('');
    $('empty').hidden = list.length > 0;
    $('empty').textContent = d.error ? ('加载失败：' + d.error) : '还没有商品数据';
  }catch(e){
    $('empty').hidden = false;
    $('empty').textContent = '加载失败：' + e;
  }
}

$('refresh').onclick = load;
load();
setInterval(load, 30000);
</script>
</body>
</html>
"""


# ---------------------------------------------------------------- 服务

def make_handler(get_state, on_control):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype="application/json; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                pass

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            if path == "/products":
                return self._send(200, PRODUCTS_PAGE.encode("utf-8"),
                                  "text/html; charset=utf-8")
            if path == "/api/products":
                # 商品快照单独放 data/products.json，前台页面与主看板解耦
                p = Path(__file__).resolve().parent / "data" / "products.json"
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    data = {"error": "还没有商品数据", "products": []}
                except Exception as e:
                    data = {"error": f"{type(e).__name__}: {e}", "products": []}
                return self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"))
            if path == "/api/state":
                try:
                    data = get_state()
                except Exception as e:
                    data = {"error": f"{type(e).__name__}: {e}"}
                return self._send(200, json.dumps(data, ensure_ascii=False,
                                                  default=str).encode("utf-8"))
            if path == "/api/sentiment":
                # 复用 /api/state 里的 sentiment 结构，避免两处口径漂移
                try:
                    sent = (get_state() or {}).get("sentiment") or {}
                except Exception as e:
                    sent = {"error": f"{type(e).__name__}: {e}"}
                return self._send(200, json.dumps(sent, ensure_ascii=False,
                                                  default=str).encode("utf-8"))
            if path == "/health":
                return self._send(200, json.dumps({"ok": True}).encode())
            if path == "/audit.csv":
                # 直接把这一场的审计 CSV 甩下来，方便当场存档、丢进 Excel 复盘。
                try:
                    st = get_state()
                    ap = ((st.get("audit") or {}).get("path"))
                    p = Path(ap) if ap else None
                    if not p or not p.exists():
                        return self._send(404, b'{"error":"no audit file"}')
                    body = p.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Disposition",
                                     f'attachment; filename="{p.name}"')
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return None
                except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
                    return None
                except Exception as e:
                    return self._send(500, json.dumps({"error": str(e)}).encode())
            return self._send(404, b'{"error":"not found"}')

        def do_POST(self):
            path = urlparse(self.path).path
            if path == "/api/control":
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b"{}"
                try:
                    body = json.loads(raw or b"{}")
                except Exception:
                    body = {}
                try:
                    r = on_control(body)
                except Exception as e:
                    r = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                return self._send(200, json.dumps(r, ensure_ascii=False).encode("utf-8"))
            return self._send(404, b'{"error":"not found"}')

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
                self.close_connection = True

    return H


class ConsoleServer:
    def __init__(self, get_state, on_control, port: int = 8902, host: str = "127.0.0.1"):
        self.port = port
        # 端口被占时必须炸掉，不能悄悄接管。Windows 的 SO_REUSEADDR 语义和
        # Unix 不同：两个进程绑同一端口都能成功，请求随机落到其中一个，
        # 于是新进程的看板显示的是老进程的数据（看着像"数据对不上"）。
        # 先自己试绑一次，占着就报错，报错信息里带上是谁占的。
        self._check_port_free(host, port)
        self.httpd = ThreadingHTTPServer((host, port), make_handler(get_state, on_control))
        self.httpd.daemon_threads = True
        self.thread: threading.Thread | None = None

    @staticmethod
    def _check_port_free(host: str, port: int) -> None:
        import socket
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # 故意不设 SO_REUSEADDR：要的就是"别人占着就绑不上"
            probe.bind((host, port))
        except OSError:
            raise SystemExit(
                f"[console] 端口 {port} 已被占用，启动中止。\n"
                f"          多半是上一个中控台还在跑（看板会显示成旧实例的数据，"
                f"别被骗）。\n"
                f"          换个端口：--port 8903；"
                f"或先结束占用进程：netstat -ano | findstr :{port}")
        finally:
            probe.close()

    def start(self):
        self.thread = threading.Thread(target=self._serve, daemon=True, name="console-http")
        self.thread.start()
        return self

    def _serve(self):
        try:
            self.httpd.serve_forever(poll_interval=0.3)
        except Exception:
            pass

    def stop(self):
        try:
            self.httpd.shutdown()
        except Exception:
            pass

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"
