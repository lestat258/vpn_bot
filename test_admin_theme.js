"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const key = "vpn-admin-theme-mode";
const html = fs.readFileSync("templates/admin_theme.html", "utf8");
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
function browser({dark=false, saved=null, denied=false, legacy=false}={}) {
    const values = new Map(legacy ? [["vpn-admin-theme","dark"]] : []);
    if(saved!==null) values.set(key,saved);
    const events = {}, windowEvents = {}, mediaEvents = {};
    const select = {value:"system",matches: s=>s==="[data-theme-choice]"};
    const root = {dataset:{}}, meta = {content:""};
    const media = {matches:dark,addEventListener:(e,fn)=>mediaEvents[e]=fn};
    const localStorage = {getItem:k=>{if(denied)throw Error("denied");return values.get(k)??null;},
        setItem:(k,v)=>{if(denied)throw Error("denied");values.set(k,v);}};
    const document = {documentElement:root,querySelector:()=>meta,querySelectorAll:()=>[select],
        addEventListener:(e,fn)=>events[e]=fn,hidden:false};
    const window = {matchMedia:()=>media,addEventListener:(e,fn)=>windowEvents[e]=fn};
    vm.runInNewContext(script,{document,window,localStorage});
    return {root,meta,select,values,theme:()=>root.dataset.theme, mode:()=>root.dataset.themeMode,
        changeSystem:dark=>{media.matches=dark;mediaEvents.change();},
        choose:v=>{select.value=v;events.change({target:select});},
        otherTab:v=>{values.set(key,v);windowEvents.storage({key});},
        resume:v=>{values.set(key,v);windowEvents.pageshow();}};
}
let b=browser({legacy:true});
assert.equal(b.theme(),"light"); assert.equal(b.mode(),"system"); assert.equal(b.values.has(key),false);
b.changeSystem(true); assert.equal(b.theme(),"dark"); assert.equal(b.meta.content,"#0d1117");
b.choose("light"); b.changeSystem(true); assert.equal(b.theme(),"light"); assert.equal(b.values.get(key),"light");
b.choose("system"); assert.equal(b.theme(),"dark"); b.changeSystem(false); assert.equal(b.theme(),"light");
b.otherTab("dark"); assert.equal(b.theme(),"dark"); assert.equal(b.select.value,"dark");
b.resume("system"); assert.equal(b.theme(),"light"); assert.equal(b.select.value,"system");
b=browser({saved:"dark"}); assert.equal(b.theme(),"dark"); b.changeSystem(false); assert.equal(b.theme(),"dark");
b=browser({saved:"invalid"}); assert.equal(b.mode(),"system");
b=browser({denied:true}); b.choose("dark"); assert.equal(b.theme(),"dark"); b.changeSystem(false); assert.equal(b.theme(),"dark");
b.choose("system"); b.changeSystem(true); assert.equal(b.theme(),"dark");
for(const file of ["base","login","edit_server_safe","server_inbounds"]){
    const t=fs.readFileSync("templates/"+file+".html","utf8");
    assert.equal(t.split('{% include "admin_theme.html" %}').length,2,file);
    assert.ok(t.indexOf('{% include "admin_theme.html" %}')<t.indexOf("</head>"),file);
    assert.ok(t.includes('{% include "admin_theme_control.html" %}'),file);
}
const promo=fs.readFileSync("templates/edit_promocode.html","utf8");
assert.ok(promo.startsWith('{% extends "base.html" %}'));
assert.ok(promo.includes("{% block content %}") && !promo.includes("<html"));
console.log("Shared theme behavior and template wiring: OK");
