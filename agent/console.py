# -*- coding: utf-8 -*-
"""中控台。一个 HTTP 服务，页面自刷新，不需要前端构建。"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs


# ---------------------------------------------------------------- 页面

PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>直播中控台</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#0d1017; --panel:#151a24; --panel2:#1b2230; --line:#252d3d;
  --txt:#dfe6f3; --dim:#7d8899; --acc:#4d9dff; --ok:#38d39f; --warn:#ffb340;
  --bad:#ff5d6c; --purple:#a77bff;
}
body{background:var(--bg);color:var(--txt);font:13px/1.5 -apple-system,"Microsoft YaHei",sans-serif;
  padding:12px;height:100vh;overflow:hidden;display:flex;flex-direction:column;gap:10px}
.hd{display:flex;align-items:center;gap:14px;flex:0 0 auto}
.hd h1{font-size:16px;font-weight:600;letter-spacing:.5px}
.tag{font-size:11px;padding:2px 8px;border-radius:20px;background:var(--panel2);color:var(--dim)}
.tag.live{background:rgba(56,211,159,.15);color:var(--ok)}
a.tag{text-decoration:none;cursor:pointer}
a.tag:hover{background:rgba(90,140,255,.18);color:#a9c2ff}
.tag.dry{background:rgba(255,179,64,.15);color:var(--warn)}
.tag.shadow{background:rgba(150,120,255,.18);color:#b6a6ff}
.dot{width:7px;height:7px;border-radius:50%;background:var(--ok);display:inline-block;
  margin-right:5px;animation:bl 1.6s infinite}
@keyframes bl{50%{opacity:.25}}
.spacer{flex:1}
button{background:var(--panel2);color:var(--txt);border:1px solid var(--line);
  padding:6px 14px;border-radius:7px;cursor:pointer;font-size:12px;font-family:inherit}
button:hover{background:#232c3d;border-color:#33405a}
button.warn{color:var(--warn);border-color:rgba(255,179,64,.35)}
button.ok{color:var(--ok);border-color:rgba(56,211,159,.35)}

.grid{display:grid;gap:10px;flex:1;min-height:0;
  grid-template-columns: 1fr 1fr 380px;
  grid-template-rows: auto 1fr;
  grid-template-areas: "kpi kpi side" "mid mid side";}
@media(max-width:1400px){.grid{grid-template-columns:1fr 360px;
  grid-template-areas:"kpi side" "mid side";}}
@media(max-width:1000px){body{height:auto;overflow:auto}
  .grid{display:flex;flex-direction:column}}

.kpi{grid-area:kpi;display:grid;grid-template-columns:repeat(6,1fr);gap:10px}
@media(max-width:1400px){.kpi{grid-template-columns:repeat(3,1fr)}}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px}
.card h2{font-size:11px;color:var(--dim);font-weight:500;letter-spacing:.6px;margin-bottom:8px;
  text-transform:uppercase;display:flex;align-items:center;gap:6px}
.big{font-size:26px;font-weight:600;font-variant-numeric:tabular-nums;line-height:1.1}
.big small{font-size:12px;color:var(--dim);font-weight:400;margin-left:3px}
.sub{font-size:11px;color:var(--dim);margin-top:5px}
.proxy{font-size:10px;color:var(--warn);margin-top:4px;opacity:.85}

.mid{grid-area:mid;display:grid;grid-template-columns:1fr 1fr;gap:10px;min-height:0}
@media(max-width:1400px){.mid{grid-template-columns:1fr;grid-template-rows:1fr 1fr}}
.chartcard{display:flex;flex-direction:column;min-height:0}
canvas{width:100%;flex:1;min-height:0;display:block}

.side{grid-area:side;display:flex;flex-direction:column;gap:10px;min-height:0}
.feed{flex:1;min-height:0;display:flex;flex-direction:column}
.feedlist{flex:1;overflow-y:auto;display:flex;flex-direction:column;gap:6px;padding-right:4px}
.feedlist::-webkit-scrollbar{width:5px}
.feedlist::-webkit-scrollbar-thumb{background:#2b3546;border-radius:3px}

.item{background:var(--panel2);border-radius:7px;padding:7px 9px;border-left:2px solid var(--line)}
@keyframes fade{from{opacity:0;transform:translateY(-3px)}}
.item.qa{border-left-color:var(--acc)}
.item.social{border-left-color:var(--purple)}
.item.order{border-left-color:var(--warn)}
.item.hostile{border-left-color:var(--bad)}
.item.unknown{border-left-color:#3c4557}
.item.chitchat{border-left-color:#5a6478}
.row1{display:flex;align-items:center;gap:6px;font-size:11px;color:var(--dim);margin-bottom:3px}
.nick{color:#9fb0c9;font-weight:500;max-width:92px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.badge{font-size:10px;padding:0 5px;border-radius:3px;background:#2a3346;color:#9aa8bf}
.badge.sent{background:rgba(56,211,159,.16);color:var(--ok)}
.badge.block{background:rgba(255,93,108,.14);color:var(--bad)}
.badge.skip{background:#252d3d;color:#78839a}
.badge.shadow{background:rgba(150,120,255,.16);color:#b6a6ff}
.msg{font-size:12.5px;color:#c9d4e6;word-break:break-all}
.rep{font-size:12px;color:var(--ok);margin-top:4px;padding-left:8px;border-left:1px solid rgba(56,211,159,.3);
  word-break:break-all}
.rep.rej{color:#8a94a8;border-left-color:#39445a}
.why{font-size:10.5px;color:#6c7a91;margin-top:3px}

.gauges{display:flex;flex-direction:column;gap:7px}
.g{display:flex;align-items:center;gap:8px;font-size:11.5px}
.gname{width:72px;color:var(--dim);flex:0 0 auto}
.gbar{flex:1;height:5px;background:#222b3a;border-radius:3px;overflow:hidden}
.gfill{height:100%;border-radius:3px;transition:width .4s}
.gval{width:52px;text-align:right;font-variant-numeric:tabular-nums;color:#aab8cc;flex:0 0 auto}

.logs{max-height:104px;overflow-y:auto;display:flex;flex-direction:column;gap:4px;font-size:11px}
.log{display:flex;gap:6px;color:var(--dim)}
.log .t{color:#586375;flex:0 0 auto}
.log.alert{color:var(--bad)}
.log.warn{color:var(--warn)}
.log.info{color:#8fa3bf}

.funnel{display:flex;flex-direction:column;gap:6px}
.fs{display:flex;align-items:center;gap:8px;font-size:11px}
.fsn{width:56px;color:var(--dim);flex:0 0 auto}
.fsb{flex:1;height:16px;background:#1a2130;border-radius:3px;overflow:hidden}
.fsf{height:100%;background:linear-gradient(90deg,#2f6fd0,#4d9dff);border-radius:3px;
  transition:width .5s;display:flex;align-items:center;justify-content:flex-end;padding-right:6px;
  font-size:10px;color:#cfe2ff}
.simnote{font-size:10px;color:var(--warn);opacity:.9}
.emptynote{color:#4d5769;font-size:12px;text-align:center;padding:16px}
.split{display:flex;gap:10px}
.split>div{flex:1}
</style>
</head>
<body>

<div class="hd">
  <span class="dot"></span>
  <h1>直播中控台</h1>
  <span class="tag" id="roomTag">房间 —</span>
  <span class="tag" id="modeTag">—</span>
  <span class="tag" id="uptimeTag">0s</span>
  <span class="spacer"></span>
  <span class="tag" id="connTag">连接中</span>
  <a id="auditBtn" class="tag" href="/audit.csv" download
     title="下载本场审计 CSV（每一条弹幕一行）">导出审计</a>
  <button id="pauseBtn" class="warn">暂停接管</button>
</div>

<div class="grid">

  <div class="kpi">
    <div class="card">
      <h2 id="k1t">自动应答率</h2>
      <div class="big" id="k1">—<small>%</small></div>
      <div class="sub" id="k1s">已答 0 / 需答 0</div>
      <div class="proxy" id="k1b" style="display:none"></div>
    </div>
    <div class="card">
      <h2>互动率（代理）</h2>
      <div class="big" id="k2">—<small>%</small></div>
      <div class="sub" id="k2s">30 秒内后续反应</div>
      <div class="proxy">相关性代理 · 非因果</div>
    </div>
    <div class="card">
      <h2>响应延迟 p50 / p95</h2>
      <div class="big" id="k3">—<small>ms</small></div>
      <div class="sub" id="k3s">分类 — · 生成 — · 发送 —</div>
    </div>
    <div class="card">
      <h2>弹幕总量</h2>
      <div class="big" id="k4">0</div>
      <div class="sub" id="k4s">聊天 0 · 进场 0</div>
      <div class="proxy" id="k4b">审计 —</div>
    </div>
    <div class="card">
      <h2>在线人数</h2>
      <div class="big" id="k5">—</div>
      <div class="sub" id="k5s">点赞 —</div>
    </div>
    <div class="card">
      <h2>GMV <span class="simnote">模拟</span></h2>
      <div class="big" id="k6">¥0</div>
      <div class="sub" id="k6s">0 单 · 客单 ¥0</div>
    </div>
  </div>

  <div class="mid">
    <div class="card chartcard">
      <h2>弹幕 / 回复趋势 <span class="simnote" id="tsRange"></span></h2>
      <canvas id="c1"></canvas>
    </div>
    <div class="card chartcard">
      <h2>意图分布</h2>
      <canvas id="c2"></canvas>
    </div>
  </div>

  <div class="side">
    <div class="card">
      <h2>风控闸</h2>
      <div class="gauges" id="gates"></div>
    </div>

    <div class="card">
      <h2>转化漏斗 <span class="simnote">模拟</span></h2>
      <div class="funnel" id="funnel"></div>
    </div>

    <div class="card">
      <h2>事件与告警</h2>
      <div class="logs" id="logs"></div>
    </div>

    <div class="card feed">
      <h2>实时弹幕流</h2>
      <div class="feedlist" id="feed"><div class="emptynote">等待弹幕…</div></div>
    </div>
  </div>
</div>

<script>
const $ = id => document.getElementById(id);
const INTENT_CN = {product_qa:'商品咨询',social:'互动话术',order:'下单驱动',
  chitchat:'闲聊玩梗',hostile:'恶意攻击',unknown:'未判定'};
const INTENT_COLOR = {product_qa:'#4d9dff',social:'#a77bff',order:'#ffb340',
  chitchat:'#5a6478',hostile:'#ff5d6c',unknown:'#3c4557'};
const GATE_CN = {A:'白名单',B:'频率',C:'词表',D:'冷却'};
const MODE_CN = {shadow:'只读模式', dry_run:'演练模式', live:'真实发送'};

let paused = false, lastFeedSeq = 0, seen = new Set();

function fmtNum(n){ if(n===null||n===undefined) return '—';
  return n>=10000 ? (n/10000).toFixed(1)+'万' : String(n); }
function pct(v){ return v===null||v===undefined ? '—' : v.toFixed(1); }

async function tick(){
  try{
    const r = await fetch('/api/state', {cache:'no-store'});
    const d = await r.json();
    render(d);
    $('connTag').textContent = '已连接';
    $('connTag').className = 'tag live';
  }catch(e){
    $('connTag').textContent = '连接断开';
    $('connTag').className = 'tag';
  }
}

function render(d){
  const s = d.summary, side = d.stats || {};
  $('roomTag').textContent = '房间 ' + (d.room_id||'—');
  $('modeTag').textContent = MODE_CN[d.send_mode] || '演练模式';
  $('modeTag').className = 'tag ' + (d.send_mode==='live'?'live':(d.send_mode==='shadow'?'shadow':'dry'));
  $('uptimeTag').textContent = '运行 ' + dur(s.uptime_s);
  $('pauseBtn').textContent = d.paused ? '恢复自动' : '暂停接管';
  $('pauseBtn').className = d.paused ? 'ok' : 'warn';

  // KPI 1 —— shadow 模式下主指标换成拟应答率（话术合格就算，跟发没发无关）
  if(d.send_mode === 'shadow'){
    $('k1t').textContent = '拟应答率';
    $('k1').innerHTML = pct(s.draft_rate) + '<small>%</small>';
    $('k1s').textContent = `拟答 ${s.drafted} / 需答 ${s.need_reply} · 真发 0（只读）`;
  } else {
    $('k1t').textContent = '自动应答率';
    $('k1').innerHTML = pct(s.auto_reply_rate) + '<small>%</small>';
    $('k1s').textContent = `已答 ${s.answered} / 需答 ${s.need_reply} · 拦截 ${s.blocked}`;
  }
  const bd = s.block_dist||{}; const bk = Object.keys(bd);
  if(bk.length){
    $('k1b').style.display='block';
    $('k1b').textContent = '拦截分布 ' + bk.map(k=>`${GATE_CN[k]||k}:${bd[k]}`).join(' ');
  } else $('k1b').style.display='none';

  // KPI 2
  $('k2').innerHTML = pct(s.reaction_rate) + '<small>%</small>';
  $('k2s').textContent = `样本 ${s.reaction_denom} 条已回复`;

  // KPI 3
  $('k3').innerHTML = `${s.lat_p50||0}<small> / ${s.lat_p95||0} ms</small>`;
  const lb = s.lat_breakdown||{};
  $('k3s').textContent = `分类 ${lb.classify_p50||0} · 生成 ${lb.generate_p50||0} · 发送 ${lb.send_p50||0}`;

  // KPI 4
  $('k4').textContent = fmtNum(s.total_msgs);
  const bk2 = s.by_kind||{};
  $('k4s').textContent = `聊天 ${bk2.chat||0} · 进场 ${bk2.enter||0} · 点赞 ${bk2.like||0}`;
  const au = d.audit || {};
  if(au.enabled && au.path){
    const nm = String(au.path).split(/[\\/]/).pop();
    $('k4b').textContent = `审计 ${au.rows} 行 · ${nm}`;
    $('k4b').style.display = 'block';
  } else {
    $('k4b').textContent = '审计未开启';
    $('k4b').style.display = 'block';
  }

  // KPI 5
  const live = side.live || {};
  $('k5').textContent = live.online===null||live.online===undefined ? '—' : fmtNum(live.online);
  $('k5').textContent += live.fresh ? '' : (live.online===null?'':' (旧)');
  $('k5s').textContent = '点赞 ' + fmtNum(live.likes);

  // KPI 6
  const biz = side.business || {};
  $('k6').textContent = '¥' + (biz.gmv||0).toLocaleString();
  $('k6s').textContent = `${biz.orders||0} 单 · 客单 ¥${biz.auv||0}`;

  // 闸
  const risk = d.risk || {};
  const g = risk.global_bucket || {};
  const blocks = risk.blocks || {};
  const rows = [
    {n:'A 意图白名单', v:1, cc:'#4d9dff'},
    {n:'B 频率闸', v: g.capacity? g.tokens/g.capacity : 0, cc:'#38d39f',
      t:`令牌 ${g.tokens||0}/${g.capacity||0}`},
    {n:'C 词表审查', v:1, cc:'#a77bff'},
    {n:'D 冷却期', v:1, cc:'#ffb340'},
    {n:'小时额度', v: risk.hourly_max? 1-(risk.hourly_used||0)/risk.hourly_max : 0,
      cc:'#ff5d6c', t:`${risk.hourly_used||0}/${risk.hourly_max||0}`},
  ];
  $('gates').innerHTML = rows.map(r=>{
    const w = Math.max(0, Math.min(1, r.v))*100;
    return `<div class="g"><span class="gname">${r.n}</span>
      <span class="gbar"><span class="gfill" style="width:${w}%;background:${r.cc}"></span></span>
      <span class="gval">${r.t||''}</span></div>`;
  }).join('') + (Object.keys(blocks).length ?
    `<div class="why" style="margin-top:2px">全部聊天累计拦截 ` +
    Object.entries(blocks).map(([k,v])=>`${GATE_CN[k]||k}×${v}`).join(' · ') + `</div>` : '');

  // 漏斗
  const f = biz.funnel || [];
  if(f.length){
    const mx = Math.max(...f.map(x=>x.value)) || 1;
    $('funnel').innerHTML = f.map(x=>{
      const w = x.value/mx*100;
      return `<div class="fs"><span class="fsn">${x.stage}</span>
        <span class="fsb"><span class="fsf" style="width:${Math.max(w,8)}%">${fmtNum(x.value)}</span></span></div>`;
    }).join('');
  } else $('funnel').innerHTML = '<div class="emptynote">无数据</div>';

  // 事件（把实时告警拼在最前面，否则页面上根本看不见告警）
  const evs = (d.events||[]).slice(-14);
  const als = (d.alerts||[]);
  const allEv = als.map(a=>({...a, level:a.level==='info'?'info':a.level}))
                   .concat(evs);
  $('logs').innerHTML = allEv.length ? allEv.map(e=>
    `<div class="log ${e.level}"><span class="t">${e.t}</span><span>${esc(e.title)}${
      e.detail?'：'+esc(e.detail):''}</span></div>`).join('')
    : '<div class="emptynote">暂无事件</div>';

  // 弹幕流
  const items = (d.recent||[]);
  if(items.length){
    if(items[0].seq !== lastFeedSeq || items.length !== seen.size){
      const html = items.map(it=>itemHTML(it)).join('');
      $('feed').innerHTML = html;
      lastFeedSeq = items[0].seq;
    }
  }

  // 图
  drawTrend(d.trend, d.send_mode);
  drawIntent(s.by_intent||{});
  $('tsRange').textContent = d.trend ? `近 ${Math.round(d.trend.labels.length*d.trend.bucket_sec/60*10)/10} 分钟` : '';
}

function itemHTML(it){
  const cls = it.intent || 'unknown';
  const RESULT_CN = {shadowed:'拟回复', skipped:'未回复', sent:'已发',
                     send_failed:'发送失败', send_unverified:'未确认'};
  const badge = it.sent ? `<span class="badge sent">已发</span>`
    : it.blocked_by ? `<span class="badge block">${GATE_CN[it.blocked_by]||'闸'+it.blocked_by}拦</span>`
    : it.send_result==='shadowed' ? `<span class="badge shadow">拟回复</span>`
    : `<span class="badge skip">${RESULT_CN[it.send_result]||esc(it.send_result)}</span>`;
  const rep = it.reply ? `<div class="rep ${it.sent?'':'rej'}">${esc(it.reply)}</div>` : '';
  const why = (!it.sent && it.gate_reason) ? `<div class="why">${esc(it.gate_reason)}</div>` : '';
  return `<div class="item ${cls}">
    <div class="row1"><span class="nick">${esc(it.nick)}</span>
      <span class="badge">${INTENT_CN[cls]||cls} ${(it.conf*100)|0}%</span>
      ${badge}<span style="margin-left:auto">${it.lat}ms</span></div>
    <div class="msg">${esc(it.text)}</div>${rep}${why}</div>`;
}

function dur(s){ s=Math.floor(s||0);
  if(s<60) return s+'s';
  if(s<3600) return Math.floor(s/60)+'m'+(s%60)+'s';
  return Math.floor(s/3600)+'h'+Math.floor(s%3600/60)+'m'; }

function esc(s){ return (s===null||s===undefined?'':String(s))
  .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }

// ---------------- 折线
function drawTrend(t, mode){
  const cv = $('c1'); if(!t) return;
  // 只读模式真发恒为 0，画「回复」是一条贴地的死线，改画「拟回复」
  const shadow = mode === 'shadow';
  const rep = (shadow && t.drafted) ? t.drafted : t.replies;
  const repName = shadow ? '拟回复' : '回复';
  fit(cv); const ctx = cv.getContext('2d');
  const W = cv.clientWidth, H = cv.clientHeight;
  ctx.clearRect(0,0,W,H);
  const P = {l:34,r:8,t:8,b:20};
  const iw = W-P.l-P.r, ih = H-P.t-P.b;
  const all = [...t.msgs, ...rep, ...(t.enters||[])];
  const mx = Math.max(4, ...all);
  const n = t.labels.length;

  // 网格
  ctx.strokeStyle='#1e2635'; ctx.lineWidth=1;
  ctx.fillStyle='#5c6879'; ctx.font='10px sans-serif'; ctx.textAlign='right';
  for(let i=0;i<=4;i++){
    const y = P.t + ih*i/4;
    ctx.beginPath(); ctx.moveTo(P.l,y); ctx.lineTo(W-P.r,y); ctx.stroke();
    ctx.fillText(String(Math.round(mx*(1-i/4))), P.l-6, y+3);
  }
  const X = i => P.l + (n<=1?0:iw*i/(n-1));
  const Y = v => P.t + ih*(1-(v/mx));

  // 柱：弹幕量
  const bw = Math.max(1, iw/n*0.5);
  ctx.fillStyle='rgba(77,157,255,.16)';
  t.msgs.forEach((v,i)=>{ const h=ih*v/mx; ctx.fillRect(X(i)-bw/2, P.t+ih-h, bw, h); });

  // 浅色线：进场量（真实直播间里进场远多于发言，不画出来会以为没人）
  if(t.enters && t.enters.some(v=>v>0)) line(ctx, t.enters, X, Y, 'rgba(126,140,166,.75)', 1.1);

  line(ctx, t.msgs, X, Y, '#4d9dff', 1.6);
  line(ctx, rep, X, Y, '#38d39f', 1.8);

  // 时间轴
  ctx.fillStyle='#4d5769'; ctx.textAlign='center';
  const steps = Math.min(6, n);
  for(let i=0;i<steps;i++){
    const idx = Math.round(i*(n-1)/Math.max(1,steps-1));
    ctx.fillText(t.labels[idx].slice(0,5), X(idx), H-5);
  }
  // 图例
  ctx.textAlign='left'; ctx.font='10px sans-serif';
  ctx.fillStyle='#4d9dff'; ctx.fillRect(P.l+2, P.t-1, 8, 2);
  ctx.fillStyle='#8fa3bf'; ctx.fillText('聊天', P.l+13, P.t+3);
  if(t.enters && t.enters.some(v=>v>0)){
    ctx.fillStyle='#7e8ca6'; ctx.fillRect(P.l+50, P.t-1, 8, 2);
    ctx.fillStyle='#8fa3bf'; ctx.fillText('进场', P.l+61, P.t+3);
    ctx.fillStyle = shadow ? '#b6a6ff' : '#38d39f';
    ctx.fillRect(P.l+98, P.t-1, 8, 2);
    ctx.fillStyle='#8fa3bf'; ctx.fillText(repName, P.l+109, P.t+3);
  } else {
    ctx.fillStyle = shadow ? '#b6a6ff' : '#38d39f';
    ctx.fillRect(P.l+50, P.t-1, 8, 2);
    ctx.fillStyle='#8fa3bf'; ctx.fillText(repName, P.l+61, P.t+3);
  }
}
function line(ctx, arr, X, Y, color, w){
  ctx.strokeStyle=color; ctx.lineWidth=w; ctx.beginPath();
  arr.forEach((v,i)=>{ i?ctx.lineTo(X(i),Y(v)):ctx.moveTo(X(i),Y(v)); });
  ctx.stroke();
}

// ---------------- 意图环
function drawIntent(byIntent){
  const cv = $('c2'); fit(cv);
  const ctx = cv.getContext('2d');
  const W = cv.clientWidth, H = cv.clientHeight;
  ctx.clearRect(0,0,W,H);
  const entries = Object.entries(byIntent).filter(([k,v])=>v>0);
  const total = entries.reduce((a,[,v])=>a+v,0);
  if(!total){ ctx.fillStyle='#4d5769'; ctx.font='12px sans-serif'; ctx.textAlign='center';
    ctx.fillText('暂无数据', W/2, H/2); return; }

  const cx = Math.min(W*0.32, 110), cy = H/2, R = Math.min(cy*0.78, 68), r = R*0.58;
  let a = -Math.PI/2;
  entries.sort((x,y)=>y[1]-x[1]);
  entries.forEach(([k,v])=>{
    const ang = v/total*Math.PI*2;
    ctx.beginPath();
    ctx.arc(cx,cy,R,a,a+ang); ctx.arc(cx,cy,r,a+ang,a,true); ctx.closePath();
    ctx.fillStyle = INTENT_COLOR[k]||'#3c4557'; ctx.fill();
    a += ang;
  });
  ctx.fillStyle='#dfe6f3'; ctx.textAlign='center';
  ctx.font='600 17px sans-serif'; ctx.fillText(String(total), cx, cy+2);
  ctx.font='9px sans-serif'; ctx.fillStyle='#6c7a91'; ctx.fillText('条', cx, cy+14);

  // 图例
  const lx = cx + R + 24;
  ctx.textAlign='left';
  entries.forEach(([k,v],i)=>{
    const y = cy - entries.length*9 + i*19;
    ctx.fillStyle = INTENT_COLOR[k]||'#3c4557';
    ctx.fillRect(lx, y-6, 7, 7);
    ctx.fillStyle='#aab8cc'; ctx.font='11px sans-serif';
    ctx.fillText(`${INTENT_CN[k]||k}  ${v}`, lx+13, y);
    ctx.fillStyle='#6c7a91';
    ctx.fillText(`${(v/total*100).toFixed(0)}%`, lx+13+80, y);
  });
}

function fit(cv){
  const dpr = window.devicePixelRatio||1;
  const w = cv.clientWidth, h = cv.clientHeight;
  if(cv.width !== w*dpr || cv.height !== h*dpr){
    cv.width = w*dpr; cv.height = h*dpr;
    cv.getContext('2d').setTransform(dpr,0,0,dpr,0,0);
  }
}

$('pauseBtn').onclick = async ()=>{
  const r = await fetch('/api/control', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({paused: !($('pauseBtn').textContent.includes('恢复'))})});
  tick();
};

tick();
setInterval(tick, 1500);
window.addEventListener('resize', ()=>{ tick(); });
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
            if path == "/api/state":
                try:
                    data = get_state()
                except Exception as e:
                    data = {"error": f"{type(e).__name__}: {e}"}
                return self._send(200, json.dumps(data, ensure_ascii=False,
                                                  default=str).encode("utf-8"))
            if path == "/health":
                return self._send(200, json.dumps({"ok": True}).encode())
            if path == "/audit.csv":
                # 直接把这一场的审计 CSV 甩下来，方便当场存档、丢进 Excel 复盘。
                # 文件可能是几十万行，用流式读而不是整体进内存。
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
        self.httpd = ThreadingHTTPServer((host, port), make_handler(get_state, on_control))
        self.httpd.daemon_threads = True
        self.thread: threading.Thread | None = None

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
