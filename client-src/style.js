// 只用 DSH 主题令牌（--dsw-alias-*），亮色和暗色自动跟随。类名统一加 acad- 前缀。
export const STYLE = `
.acad-root{--acad-ok:var(--dsw-alias-state-success-primary);--acad-warn:var(--dsw-alias-state-warn-primary);--acad-bad:var(--dsw-alias-state-error-primary);--acad-active:var(--dsw-alias-brand-primary);
  box-sizing:border-box;display:flex;flex-direction:column;gap:12px;width:100%;height:100%;overflow:auto;padding:12px;color:var(--dsw-alias-label-primary);background:var(--dsw-alias-bg-base);font:13px/1.5 var(--dsw-font-family,system-ui)}
.acad-root *{box-sizing:border-box}
.acad-center{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;min-height:200px;text-align:center;color:var(--dsw-alias-label-secondary);padding:0 20px}
.acad-spinner{display:inline-block;width:16px;height:16px;border:2px solid var(--dsw-alias-border-l2);border-top-color:var(--acad-active,var(--dsw-alias-brand-primary));border-radius:50%;animation:acad-spin .8s linear infinite;flex:none}
@keyframes acad-spin{to{transform:rotate(360deg)}}
@keyframes acad-pulse{0%,100%{opacity:1}50%{opacity:.45}}
@keyframes acad-rise{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
@keyframes acad-fill{from{transform:scaleX(0)}to{transform:scaleX(1)}}
.acad-link{border:0;background:transparent;color:var(--acad-active);font:inherit;cursor:pointer;text-decoration:underline;padding:0}

/* 头部：文档名、状态徽标、需求摘要 */
.acad-head{display:flex;flex-direction:column;gap:4px}
.acad-head-row{display:flex;align-items:center;gap:8px;min-width:0}
.acad-doc{flex:1;min-width:0;font-size:15px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.acad-badge{flex:none;display:inline-flex;align-items:center;gap:5px;height:22px;padding:0 9px;border-radius:999px;font-size:12px;font-weight:600;color:var(--c);background:color-mix(in srgb,var(--c) 14%,transparent)}
.acad-badge::before{content:'';width:6px;height:6px;border-radius:50%;background:var(--c)}
.acad-badge[data-tone=ok]{--c:var(--acad-ok)}.acad-badge[data-tone=warn]{--c:var(--acad-warn)}.acad-badge[data-tone=bad]{--c:var(--acad-bad)}
.acad-badge[data-tone=active]{--c:var(--acad-active)}.acad-badge[data-tone=active]::before{animation:acad-pulse 1.2s ease-in-out infinite}
.acad-sub{font-size:12px;color:var(--dsw-alias-label-secondary);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.acad-banner{padding:8px 10px;border-radius:8px;font-size:12px;color:var(--c);background:color-mix(in srgb,var(--c) 12%,transparent);border:1px solid color-mix(in srgb,var(--c) 30%,transparent)}
.acad-banner[data-tone=warn]{--c:var(--acad-warn)}.acad-banner[data-tone=bad]{--c:var(--acad-bad)}

/* 3D 舞台 */
.acad-stage{position:relative;flex:none;height:clamp(240px,46vh,460px);border:1px solid var(--dsw-alias-border-l1);border-radius:12px;overflow:hidden;background:
  radial-gradient(120% 90% at 50% 10%,color-mix(in srgb,var(--dsw-alias-brand-primary) 10%,transparent),transparent 62%),var(--dsw-alias-bg-layer-1)}
.acad-canvas{position:absolute;inset:0}
.acad-status{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;gap:8px;padding:0 16px;text-align:center;color:var(--dsw-alias-label-secondary);pointer-events:none}
.acad-overlay{position:absolute;left:8px;right:8px;display:flex;justify-content:space-between;align-items:flex-start;gap:6px;flex-wrap:wrap;pointer-events:none}
.acad-overlay>*{pointer-events:auto}
.acad-overlay-top{top:8px}
.acad-overlay-bottom{bottom:8px;align-items:flex-end}
.acad-pill-bar{display:flex;align-items:center;gap:2px;padding:3px;border:1px solid var(--dsw-alias-border-l1);border-radius:10px;background:var(--dsw-alias-bg-overlay);box-shadow:0 2px 10px rgb(0 0 0/.12);animation:acad-rise .35s .1s both}
.acad-sep{flex:none;width:1px;height:16px;margin:0 3px;background:var(--dsw-alias-border-l1)}
.acad-btn{display:inline-flex;align-items:center;justify-content:center;gap:4px;min-width:28px;height:28px;padding:0 8px;border:0;border-radius:7px;background:transparent;color:var(--dsw-alias-label-secondary);cursor:pointer;font:inherit;font-size:12px;white-space:nowrap}
.acad-btn:hover{background:var(--dsw-alias-bg-layer-2);color:var(--dsw-alias-label-primary)}
.acad-btn[data-active=true]{background:var(--dsw-alias-bg-layer-2);color:var(--acad-active)}
.acad-btn:focus-visible,.acad-tab:focus-visible,.acad-file-btn:focus-visible,.acad-thumb:focus-visible,.acad-link:focus-visible,.acad-step-head:focus-visible{outline:2px solid var(--acad-active);outline-offset:1px}
.acad-meta{display:flex;flex-direction:column;gap:1px;font-size:11.5px;line-height:1.45;color:var(--dsw-alias-label-secondary);pointer-events:none;text-shadow:0 0 6px var(--dsw-alias-bg-layer-1),0 0 2px var(--dsw-alias-bg-layer-1)}
.acad-meta .acad-hint{animation:acad-rise .4s both}
.acad-images{position:absolute;inset:0;display:flex;flex-direction:column;gap:8px;padding:50px 10px 10px;overflow:auto}
.acad-image-main{flex:1;min-height:0;display:flex;align-items:center;justify-content:center}
.acad-image-main img{max-width:100%;max-height:100%;object-fit:contain;border-radius:8px}
.acad-thumbs{flex:none;display:flex;gap:6px;justify-content:center}
.acad-thumb{width:52px;height:52px;padding:0;border:2px solid transparent;border-radius:8px;overflow:hidden;background:var(--dsw-alias-bg-layer-2);cursor:pointer}
.acad-thumb[data-active=true]{border-color:var(--acad-active)}
.acad-thumb img{width:100%;height:100%;object-fit:cover;display:block}

/* 部件列表 */
.acad-range{width:76px;accent-color:var(--dsw-alias-brand-primary)}
.acad-meta .acad-sel{color:var(--dsw-alias-brand-primary);font-weight:600}
.acad-parts-list{max-height:300px;overflow:auto;margin:0 -4px;padding:0 4px}
.acad-detail{margin-top:8px;padding:8px 10px;border-radius:9px;background:var(--dsw-alias-bg-layer-2);animation:acad-rise .2s both}
.acad-detail-title{display:flex;align-items:center;gap:7px;font-weight:600}
.acad-detail-sub{margin-top:2px;font-size:12px;color:var(--dsw-alias-label-secondary);font-family:ui-monospace,Menlo,monospace}
.acad-swatch{flex:none;width:10px;height:10px;border-radius:3px;background:var(--sw);border:1px solid rgb(0 0 0/.18)}
.acad-group-head,.acad-row{display:flex;align-items:center;border-radius:7px}
.acad-row:hover,.acad-group-head:hover{background:var(--dsw-alias-bg-layer-2)}
.acad-row[data-selected=true],.acad-group-head[data-selected=true]{background:var(--dsw-alias-bg-layer-2);box-shadow:inset 2px 0 0 var(--dsw-alias-brand-primary)}
.acad-row[data-hover=true]{background:var(--dsw-alias-bg-layer-2)}
.acad-row[data-hidden=true] .acad-row-main,.acad-group-head[data-hidden=true] .acad-row-main{opacity:.45}
.acad-row-main{flex:1;display:flex;align-items:center;gap:8px;min-width:0;height:30px;padding:0 6px;border:0;border-radius:7px;background:transparent;color:inherit;font:inherit;cursor:pointer;text-align:left}
.acad-row-main:focus-visible{outline:2px solid var(--acad-active);outline-offset:-2px}
.acad-row[data-child=true] .acad-row-main{padding-left:26px}
.acad-row-label{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.acad-row-count{flex:none;font-size:12px;color:var(--dsw-alias-label-secondary);font-variant-numeric:tabular-nums}
.acad-eye{flex:none;opacity:0}
.acad-row:hover .acad-eye,.acad-group-head:hover .acad-eye,.acad-eye:focus-visible,.acad-eye[data-active=true]{opacity:1}
.acad-chev-btn{flex:none;display:inline-flex;align-items:center;justify-content:center;width:22px;height:30px;border:0;background:transparent;color:var(--dsw-alias-label-secondary);cursor:pointer;padding:0}
.acad-chev-btn:focus-visible{outline:2px solid var(--acad-active);outline-offset:-2px;border-radius:6px}

/* 建模中：大号进度 */
.acad-build{display:flex;flex-direction:column;align-items:center;gap:14px;padding:26px 16px;border:1px solid var(--dsw-alias-border-l1);border-radius:12px;background:var(--dsw-alias-bg-layer-1)}
.acad-build-title{font-size:15px;font-weight:600}
.acad-ring{position:relative;width:84px;height:84px}
.acad-ring svg{width:100%;height:100%;transform:rotate(-90deg)}
.acad-ring circle{fill:none;stroke-width:6;stroke-linecap:round}
.acad-ring .bg{stroke:var(--dsw-alias-bg-layer-3,var(--dsw-alias-border-l1))}
.acad-ring .fg{stroke:var(--acad-active);transition:stroke-dashoffset .5s ease}
.acad-ring[data-failed=true] .fg{stroke:var(--acad-bad)}
.acad-ring-num{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:17px;font-weight:600;font-variant-numeric:tabular-nums}

/* 卡片 */
.acad-card{padding:10px 12px;border:1px solid var(--dsw-alias-border-l1);border-radius:12px;background:var(--dsw-alias-bg-layer-1);animation:acad-rise .35s both}
.acad-card-head{display:flex;align-items:center;gap:8px;margin-bottom:8px}
.acad-card-title{flex:1;min-width:0;font-weight:600}
.acad-card-aside{flex:none;font-size:12px;color:var(--dsw-alias-label-secondary)}
.acad-pill{display:inline-flex;align-items:center;gap:5px;height:20px;padding:0 8px;border-radius:999px;font-size:11.5px;font-weight:600;color:var(--c);background:color-mix(in srgb,var(--c) 14%,transparent)}
.acad-pill[data-tone=ok]{--c:var(--acad-ok)}.acad-pill[data-tone=warn]{--c:var(--acad-warn)}.acad-pill[data-tone=bad]{--c:var(--acad-bad)}.acad-pill[data-tone=muted]{--c:var(--dsw-alias-label-secondary)}
.acad-stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(104px,1fr));gap:8px}
.acad-stat[data-wide=true]{grid-column:1/-1}
.acad-stat{display:flex;flex-direction:column;gap:2px;padding:8px 10px;border-radius:9px;background:var(--dsw-alias-bg-layer-2);min-width:0}
.acad-stat-label{font-size:11.5px;color:var(--dsw-alias-label-secondary)}
.acad-stat-value{font-size:15px;font-weight:600;font-variant-numeric:tabular-nums;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.acad-card[data-stale=true] .acad-stats,.acad-card[data-stale=true] .acad-files{opacity:.5}
.acad-list{margin:8px 0 0;padding:0;list-style:none;display:flex;flex-direction:column;gap:6px}
.acad-issue{display:flex;gap:8px;align-items:flex-start;font-size:12.5px}
.acad-issue .acad-pill{flex:none;margin-top:1px}
.acad-note{margin-top:8px;font-size:11.5px;color:var(--dsw-alias-label-secondary)}
.acad-bar{height:6px;margin-top:8px;border-radius:3px;background:var(--dsw-alias-bg-layer-3,var(--dsw-alias-border-l1));overflow:hidden}
.acad-bar i{display:block;height:100%;border-radius:3px;background:var(--c);transform-origin:left;animation:acad-fill .6s both}

/* 文件 */
.acad-files{display:flex;flex-direction:column;gap:6px}
.acad-file{display:flex;align-items:center;gap:10px;padding:8px 10px;border-radius:9px;background:var(--dsw-alias-bg-layer-2);min-width:0}
.acad-ext{flex:none;display:inline-flex;align-items:center;justify-content:center;width:42px;height:30px;border-radius:7px;font-size:11px;font-weight:700;letter-spacing:.2px;color:var(--c);background:color-mix(in srgb,var(--c) 14%,transparent)}
.acad-ext[data-format=FCStd]{--c:#d9822b}.acad-ext[data-format=STEP]{--c:#3b82f6}.acad-ext[data-format=STL]{--c:#10b981}.acad-ext[data-format=GLB]{--c:#a855f7}
.acad-file-main{flex:1;min-width:0}
.acad-file-name{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.acad-file-meta{display:flex;flex-wrap:wrap;gap:0 10px;font-size:11.5px;color:var(--dsw-alias-label-secondary)}
.acad-file-meta .ok{color:var(--acad-ok)}.acad-file-meta .bad{color:var(--acad-bad)}
.acad-file-btn{flex:none;height:26px;padding:0 9px;border:1px solid var(--dsw-alias-border-l1);border-radius:7px;background:transparent;color:var(--dsw-alias-label-secondary);font:inherit;font-size:12px;cursor:pointer}
.acad-file-btn:disabled{opacity:.55;cursor:default}
.acad-file-btn:hover:not(:disabled){color:var(--dsw-alias-label-primary);background:var(--dsw-alias-bg-layer-3,var(--dsw-alias-bg-layer-2))}

/* 组成部分 */
.acad-chips{display:flex;flex-wrap:wrap;gap:6px}
.acad-chip{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:999px;background:var(--dsw-alias-bg-layer-2);font-size:12px}
.acad-chip small{color:var(--dsw-alias-label-secondary);font-size:11px}
.acad-chip-more{color:var(--dsw-alias-label-secondary)}

/* 步骤 */
.acad-steps{margin:0;padding:0;list-style:none;display:flex;flex-direction:column}
.acad-step{display:flex;align-items:flex-start;gap:9px;padding:5px 0;position:relative}
.acad-step:not(:last-child)::before{content:'';position:absolute;left:8px;top:25px;bottom:-5px;width:1.5px;background:var(--dsw-alias-border-l1)}
.acad-dot{flex:none;display:inline-flex;align-items:center;justify-content:center;width:17px;height:17px;margin-top:1px;border-radius:50%;color:#fff;background:var(--c);z-index:1}
.acad-dot svg{width:11px;height:11px}
.acad-step[data-tone=done]{--c:var(--acad-ok)}.acad-step[data-tone=active]{--c:var(--acad-active)}.acad-step[data-tone=failed]{--c:var(--acad-bad)}.acad-step[data-tone=stale]{--c:var(--acad-warn)}.acad-step[data-tone=todo]{--c:var(--dsw-alias-border-l3,var(--dsw-alias-border-l2))}
.acad-step[data-tone=active] .acad-dot{animation:acad-pulse 1.2s ease-in-out infinite}
.acad-step-main{flex:1;min-width:0}
.acad-step-line{display:flex;align-items:baseline;gap:6px;flex-wrap:wrap}
.acad-step-name{font-weight:500}
.acad-step[data-tone=todo] .acad-step-name{color:var(--dsw-alias-label-secondary)}
.acad-step-target{font-size:12px;color:var(--dsw-alias-label-secondary);font-family:ui-monospace,Menlo,monospace}
.acad-step-tag{font-size:11px;color:var(--dsw-alias-label-secondary)}
.acad-step-err{margin-top:2px;font-size:12px;color:var(--acad-bad)}
.acad-fold-head{display:flex;align-items:center;gap:8px;width:100%;padding:0;border:0;background:transparent;color:inherit;font:inherit;cursor:pointer;text-align:left}
.acad-fold-head .acad-card-title{margin:0}
.acad-chev{flex:none;display:inline-flex;transition:transform .15s;color:var(--dsw-alias-label-secondary)}
.acad-chev[data-open=true]{transform:rotate(90deg)}

/* 规划之前：分析中、规划中 */
.acad-wait{display:flex;flex-direction:column;align-items:center;gap:8px;padding:22px 12px;text-align:center}
.acad-wait-title{font-size:14px;font-weight:600}
.acad-wait-timer{font-variant-numeric:tabular-nums;color:var(--dsw-alias-label-secondary)}
.acad-wait .acad-spinner{width:22px;height:22px;border-width:3px}

/* 尺寸确认 */
.acad-confirm-bar{position:sticky;top:-12px;z-index:3;margin:-12px -12px 0;padding:10px 12px;background:var(--dsw-alias-bg-base);border-bottom:1px solid var(--dsw-alias-border-l1);display:flex;flex-direction:column;gap:6px}
.acad-meter{display:flex;height:6px;border-radius:3px;overflow:hidden;background:var(--dsw-alias-bg-layer-3,var(--dsw-alias-border-l1))}
.acad-meter i{display:block;height:100%}
.acad-meter .ok{background:var(--acad-ok)}.acad-meter .active{background:var(--acad-active)}
.acad-actions{display:flex;flex-wrap:wrap;gap:6px}
.acad-ghost{height:26px;padding:0 10px;border:1px solid var(--dsw-alias-border-l1);border-radius:7px;background:transparent;color:var(--dsw-alias-label-primary);font:inherit;font-size:12px;cursor:pointer}
.acad-ghost:hover:not(:disabled){background:var(--dsw-alias-bg-layer-2);border-color:var(--acad-active)}
.acad-ghost:disabled{opacity:.45;cursor:not-allowed}
.acad-ghost[data-primary=true]{background:var(--dsw-alias-brand-primary);border-color:var(--dsw-alias-brand-primary);color:#fff}
.acad-comp{border:1px solid var(--dsw-alias-border-l1);border-left:4px solid var(--c,var(--dsw-alias-border-l1));border-radius:10px;overflow:hidden;background:var(--dsw-alias-bg-layer-1)}
.acad-comp[data-s=confirmed]{--c:var(--acad-ok)}.acad-comp[data-s=adopted]{--c:var(--acad-active)}.acad-comp[data-s=needs]{--c:var(--acad-warn)}.acad-comp[data-s=missing],.acad-comp[data-s=invalid]{--c:var(--acad-bad)}
.acad-comp[data-sel=true]{box-shadow:0 0 0 2px var(--acad-active)}
.acad-comp-head{display:flex;align-items:baseline;gap:8px;width:100%;padding:7px 10px;border:0;background:var(--dsw-alias-bg-layer-2);color:inherit;font:inherit;cursor:pointer;text-align:left}
.acad-comp-head b{font-size:13px}
.acad-comp-head code{font-size:11px;color:var(--dsw-alias-label-secondary)}
.acad-comp-head .acad-card-aside{margin-left:auto}
.acad-dim{display:grid;gap:3px;padding:7px 10px;border-top:1px solid var(--dsw-alias-border-l1);border-left:3px solid var(--c,transparent)}
.acad-dim[data-s=confirmed]{--c:transparent}.acad-dim[data-s=adopted]{--c:var(--acad-active)}.acad-dim[data-s=needs]{--c:var(--acad-warn)}.acad-dim[data-s=missing],.acad-dim[data-s=invalid]{--c:var(--acad-bad)}
.acad-dim-l1{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
.acad-dim-name{font-family:ui-monospace,Menlo,monospace;font-size:12px}
.acad-dim-gloss{font-size:12px;color:var(--dsw-alias-label-secondary)}
.acad-dim-l2{display:flex;align-items:center;gap:8px}
.acad-dim input{width:104px;padding:3px 8px;border:1px solid var(--dsw-alias-border-l1);border-radius:6px;background:var(--dsw-alias-bg-base);color:inherit;font:inherit;text-align:right;font-variant-numeric:tabular-nums}
.acad-dim input:focus{outline:2px solid var(--acad-active);outline-offset:0}
.acad-dim[data-s=invalid] input,.acad-dim[data-s=missing] input{border-color:var(--acad-bad)}
.acad-dim[data-s=adopted] input{border-color:var(--acad-active)}
.acad-dim-unit{width:22px;font-size:12px;color:var(--dsw-alias-label-secondary)}
.acad-dim-err{margin:0;font-size:12px;color:var(--acad-bad)}
.acad-conf{margin-left:auto;font-size:11px;color:var(--dsw-alias-label-secondary)}
.acad-graph{overflow-x:auto}
.acad-graph svg{display:block;margin:0 auto;max-width:none}
.acad-graph text{fill:var(--dsw-alias-label-primary);font-family:inherit}
.acad-graph .muted{fill:var(--dsw-alias-label-secondary)}
.acad-graph .edge{fill:none;stroke:var(--dsw-alias-label-secondary);stroke-width:1.4}
.acad-graph .edge.adjacent{stroke-dasharray:5 4}.acad-graph .edge.pattern_of{stroke-dasharray:1.5 4;stroke-linecap:round}
.acad-graph .nodebox{fill:var(--dsw-alias-bg-layer-2);stroke-width:2}
.acad-graph .frame{fill:none;stroke:var(--dsw-alias-border-l2);stroke-width:1.6;stroke-dasharray:7 5}
.acad-graph .tagbox{fill:var(--dsw-alias-bg-layer-1);stroke:var(--dsw-alias-border-l2)}
.acad-graph .pill{fill:color-mix(in srgb,var(--acad-active) 14%,transparent);stroke:var(--acad-active);stroke-width:1.4}
.acad-graph .dot{fill:var(--acad-active)}.acad-graph .stem{stroke:var(--acad-active);stroke-width:1.4}
.acad-graph .bartrack{fill:var(--dsw-alias-border-l1)}
.acad-graph g.hit{cursor:pointer}
.acad-graph g.hit:focus{outline:none}
.acad-graph g.hit:focus-visible .nodebox{stroke:var(--acad-active);stroke-width:3}
.acad-graph g.sel .nodebox{stroke:var(--acad-active)!important;stroke-width:3.5}
.acad-graph .s-confirmed{--c:var(--acad-ok)}.acad-graph .s-adopted{--c:var(--acad-active)}.acad-graph .s-needs{--c:var(--acad-warn)}.acad-graph .s-missing,.acad-graph .s-invalid{--c:var(--acad-bad)}.acad-graph .s-none{--c:var(--dsw-alias-border-l2)}
.acad-notes{display:grid;gap:10px}
.acad-notes h4{margin:0 0 4px;font-size:12.5px}
.acad-notes ul{margin:0;padding-left:18px;font-size:12.5px}
.acad-notes li{margin-bottom:2px;padding:1px 4px;border-radius:4px}
.acad-notes li[data-hit=true]{background:color-mix(in srgb,var(--acad-active) 14%,transparent)}

/* 对话里的卡片 */
.acad-msg{margin:6px 0;padding:10px 12px;border:1px solid var(--dsw-alias-border-l1);border-radius:12px;background:var(--dsw-alias-bg-layer-1);font:13px/1.5 var(--dsw-font-family,system-ui);color:var(--dsw-alias-label-primary)}
.acad-msg-head{display:flex;align-items:center;gap:10px}
.acad-msg-icon{flex:none;display:inline-flex;align-items:center;justify-content:center;width:34px;height:34px;border-radius:9px;background:var(--dsw-alias-bg-layer-2);color:var(--acad-active,var(--dsw-alias-brand-primary))}
.acad-msg-text{flex:1;min-width:0}
.acad-msg-title{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.acad-msg-sub{font-size:12px;color:var(--dsw-alias-label-secondary)}
.acad-msg[data-state=error] .acad-msg-icon{color:var(--dsw-alias-state-error-primary)}
.acad-primary{flex:none;height:28px;padding:0 12px;border:0;border-radius:8px;background:var(--dsw-alias-brand-primary);color:#fff;font:inherit;cursor:pointer}
.acad-primary:hover{filter:brightness(1.08)}
@media (prefers-reduced-motion:reduce){.acad-pill-bar,.acad-card,.acad-meta .acad-hint,.acad-detail{animation:none}.acad-bar i{animation:none}.acad-badge[data-tone=active]::before,.acad-step[data-tone=active] .acad-dot{animation:none}.acad-spinner{animation-duration:2s}.acad-ring .fg{transition:none}}
`
