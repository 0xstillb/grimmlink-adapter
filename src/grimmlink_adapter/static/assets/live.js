// Only owner-scoped rates, job state and progress drive this client-side visual.
(() => {
  const $ = id => document.getElementById(id);
  const stage = $("stage"), canvas = $("sculpture"), title = $("overviewTitle");
  const english = document.documentElement.lang === "en";
  const reduce = matchMedia("(prefers-reduced-motion: reduce)");
  const read = key => { try { return localStorage.getItem("grimmlink.visual."+key); } catch { return null; } };
  const save = (key,value) => { try { localStorage.setItem("grimmlink.visual."+key,value); } catch {} };
  const modes = ["liquid","vortex","wire"];
  const energy = $("energy"), still = $("still");
  let mode = Math.max(0, modes.indexOf(read("mode")));
  let automatic = read("mode") === null || read("mode") === "auto";
  energy.value = read("intensity") ?? 65;
  still.checked = reduce.matches || read("still") === "true";
  reduce.addEventListener("change", () => { still.checked = reduce.matches || read("still") === "true"; invalidate(); });
  const speed = {offline:0, idle:.09, queue:.20, scan:.43, sync:.55, review:.12};
  const levels = [0,0,0];
  function signal(state, dt) {
    // Smooth each independent rate. The half-saturation points are in events/s.
    const ease = still.checked ? 1 : 1 - Math.exp(-dt / .63);
    const half = [3,.45,.65];
    ["scan","sync","write"].forEach((name,i)=>{
      const rate = Math.max(0, Number(stage.dataset[name]) || 0);
      levels[i] += (rate/(rate+half[i])-levels[i])*ease;
    });
    const [scan,sync,write] = levels;
    const amplitude = Math.min(1,Math.hypot(scan,sync,write));
    return {
      speed: (speed[state] ?? .09) + .25*amplitude,
      expansion: (state==="offline" ? .88 : 1) + .205*scan,
      warp: .45 + 1.32*sync,
      particles: write,
      glow: (state==="offline" ? .58 : .89) + .28*amplitude,
      amplitude,
    };
  }
  const vertex = `
    precision highp float;
    attribute vec3 seed;
    uniform float clock, power, warp, size, pixel, progress, emission;
    uniform vec2 scale, tilt;
    uniform mediump int drawMode;
    varying vec3 normal, pos;
    varying float dust;
    mat2 rot(float a){float s=sin(a), c=cos(a);return mat2(c,s,-s,c);}
    vec3 curve(float a){
      float b=a*2.+.44;
      float k=1.+.43*cos(3.*a+.22*clock);
      return vec3(k*cos(b), k*sin(b),.64*sin(3.*a+.22*clock));
    }
    float noise(vec3 p) {
      return dot(sin(p.yzx)*cos(p.zxy),vec3(.5,.35,.26));
    }
    vec3 surface(float u,float v){
      vec3 c=curve(u);
      vec3 T=normalize(curve(u+.003)-curve(u-.003));
      vec3 B=normalize(cross(T,vec3(0,0,1)));
      vec3 N=cross(B,T);
      vec3 dir=cos(v)*B+sin(v)*N;
      vec3 p=c+dir*.43;
      float ripples=noise(p*3.4+clock*.56)+.26*noise(p*7.8-clock*.23)+.055*noise(p*17.+clock*.35);
      float r=.435+.075*cos(4.*u-clock*.52)+.035*cos(v*3.+u*9.+clock);
      return c+dir*(r+(.125+warp*.14)*ripples);
    }
    void main(){
      float u=seed.x,v=seed.y;
      bool point=drawMode>1;
      dust=seed.z;
      vec3 p;
      if(point) {
        u+=clock*.24;
        float s=fract(seed.z*31.83);
        float radius=drawMode==2?.4+.12*sin(3.*u+v*2.+clock)+.15*s:.62+pow(s,3.)*1.9;
        p=curve(u)+radius*vec3(cos(v+u*4.),sin(v+u*4.),cos(v*2.));
        p.y+=(.048+.14*warp)*sin(12.*p.x+u+clock);
        p.xy*=rot(.19*warp*sin(p.z*3.+clock));
        gl_PointSize=pixel*(.55+pow(seed.z,7.)*2.4)*(.98+emission*.55);
      } else {
        p=surface(u,v);
        normal=normalize(cross(surface(u+.003,v)-p,surface(u,v+.004)-p));
      }
      float pitch=.47+tilt.y+.16*sin(clock*.42), yaw=.16+.26*cos(.41*clock)+tilt.x;
      float roll=-.58+.19*sin(clock*.48)+progress*.36;
      p.yz*=rot(pitch); p.xz*=rot(yaw); p.xy*=rot(roll);
      normal.yz*=rot(pitch); normal.xz*=rot(yaw); normal.xy*=rot(roll);
      pos=p;
      gl_Position=vec4(p.xy*scale*size*(1.+p.z*.065),-p.z*.22,1.);
    }`;
  const fragment = `
    precision highp float;
    varying vec3 normal,pos;
    varying float dust;
    uniform mediump int drawMode;
    uniform float clock,power,progress,review,scanning,emission;
    float strip(float x,float width){return 1.-smoothstep(0.,width,abs(x));}
    void main(){
      if(drawMode>1) {
        float r=length(gl_PointCoord-.5);
        float edge=1.-smoothstep(.15,.5,r);
        vec3 c=mix(vec3(.24,.018,1.),vec3(.85,.67,1.),pow(dust,3.));
        c=mix(c,vec3(.78,1.,.08),step(.94,dust)*emission);
        gl_FragColor=vec4(c*(power+emission*.4),edge*(drawMode==2?.94:.54)*(.25+.75*dust));
        return;
      }
      vec3 n=normalize(normal);
      if(n.z<0.) n=-n;
      vec3 eye=normalize(vec3(-pos.xy*.06,1.));
      vec3 r=reflect(-eye,n);
      float f=pow(1.-abs(dot(eye,n)),2.);
      float band=r.y+.22*sin(3.8*r.x+1.8*r.z)+.09*cos(8.*r.z+pos.y);
      float d=dot(r,normalize(vec3(.6,.74,.28)));
      float light=strip(band-.55,.39)+.48*strip(band+.6,.26);
      float edge=strip(band+.24,.046)+.8*strip(band-.83,.115);
      vec3 violet=mix(vec3(.38,.002,1.),vec3(.12,.025,1.),smoothstep(-1.4,1.45,pos.x));
      violet=mix(violet,vec3(.85,.025,.38),review*.43);
      vec3 c=vec3(.017,.004,.047)+violet*(.1+.75*light+.83*f+.4*edge);
      c+=vec3(.41,.21,.75)*pow(light,3.);
      c+=vec3(1.,.88,1.)*(strip(band-.62,.084)*.85+strip(d-.89,.042)*.68+strip(band+.585,.032)*.54);
      c+=vec3(.6,.48,1.)*strip(r.x+.6*r.z-.2,.036)*smoothstep(-.5,.7,r.y);
      c+=vec3(.85,.6,1.)*pow(f,3.);
      c+=vec3(.88,1.,.48)*strip(r.x+.4*r.z+.84,.011)*smoothstep(-.5,.6,r.y);
      float sweep=strip(pos.y-3.*(progress-.5),.085);
      c+=scanning*sweep*vec3(.47,.21,.96);
      if(drawMode==1)c=violet*.72+vec3(.52,.48,.85)*(.15+light+f);
      gl_FragColor=vec4(c*power,1.);
    }`;

  function buildGL(gl) {
    const program = gl.createProgram();
    for(const [kind,source] of [[gl.VERTEX_SHADER,vertex],[gl.FRAGMENT_SHADER,fragment]]) {
      const shader=gl.createShader(kind);
      gl.shaderSource(shader,source);
      gl.compileShader(shader);
      if(!gl.getShaderParameter(shader,gl.COMPILE_STATUS)) throw Error(gl.getShaderInfoLog(shader));
      gl.attachShader(program,shader);
      gl.deleteShader(shader);
    }
    gl.linkProgram(program);
    if(!gl.getProgramParameter(program,gl.LINK_STATUS)) throw Error(gl.getProgramInfoLog(program));
    gl.useProgram(program);
    const locations = {};
    const uniform = name => locations[name] ??= gl.getUniformLocation(program,name);
    const scalar = (name,x) => gl.uniform1f(uniform(name),x);
    const grid=[],triangles=[],lines=[],points=[];
    const tau=Math.PI*2, U=300,V=72;
    for(let i=0;i<U;i++) for(let j=0;j<V;j++){
      grid.push(tau*i/U,tau*j/V,0);
      const a=i*V+j,b=((i+1)%U)*V+j,c=i*V+(j+1)%V,d=((i+1)%U)*V+(j+1)%V;
      triangles.push(a,b,c,c,b,d);
      if(j%2===0) lines.push(a,b);
      if(i%3===0) lines.push(a,c);
    }
    let seed=761;
    const rand=()=> (seed=seed*16807%2147483647)/2147483647;
    for(let i=0;i<35500;i++)points.push(tau*rand(),tau*rand(),rand());
    function upload(array, index=false){
      const target=index?gl.ELEMENT_ARRAY_BUFFER:gl.ARRAY_BUFFER;
      const buffer=gl.createBuffer();
      gl.bindBuffer(target,buffer);
      gl.bufferData(target,index?new Uint16Array(array):new Float32Array(array),gl.STATIC_DRAW);
      return buffer;
    }
    const surface=upload(grid),cloud=upload(points),mesh=upload(triangles,true),web=upload(lines,true);
    const attribute=gl.getAttribLocation(program,"seed");
    gl.enableVertexAttribArray(attribute);
    function geometry(buffer,type){
      gl.bindBuffer(gl.ARRAY_BUFFER,buffer);
      gl.vertexAttribPointer(attribute,3,gl.FLOAT,false,0,0);
      gl.uniform1i(uniform("drawMode"),type);
    }
    return (time,s,z,progress,x,y,state) => {
      const w=canvas.width,h=canvas.height, aspect=w/h;
      gl.viewport(0,0,w,h);
      gl.clearColor(0,0,0,0);
      gl.clear(gl.COLOR_BUFFER_BIT|gl.DEPTH_BUFFER_BIT);
      const tall=aspect<1.7;
      gl.uniform2f(uniform("scale"),Math.min(.60,1.04/aspect),tall ? .405 : .54);
      gl.uniform2f(uniform("tilt"),x,y);
      scalar("clock",time);scalar("power",s.glow*(.58+.65*z));
      scalar("warp",s.warp*z);scalar("size",s.expansion);
      scalar("emission",s.particles*z);
      scalar("pixel",canvas.width/canvas.clientWidth);
      scalar("progress",progress);scalar("review",state==="review"?1:0);
      scalar("scanning",state==="scan"?1:0);
      gl.disable(gl.BLEND);
      gl.enable(gl.DEPTH_TEST);
      if(mode!==1){
        geometry(surface,mode);
        gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER,mode===0?mesh:web);
        gl.drawElements(mode===0?gl.TRIANGLES:gl.LINES,mode===0?triangles.length:lines.length,gl.UNSIGNED_SHORT,0);
      }
      gl.disable(gl.DEPTH_TEST);
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.SRC_ALPHA,gl.ONE);
      geometry(cloud,3);
      gl.drawArrays(gl.POINTS,0,Math.floor(5500+24000*z*s.particles));
      if(mode===1) {
        geometry(cloud,2);
        gl.drawArrays(gl.POINTS,0,35500);
      }
    };
  }

  // An inexpensive parametric ribbon keeps the same three controls available without WebGL.
  function build2D(el){
    const ctx=el.getContext("2d");
    return (time,s,z,progress) => {
      const w=el.width,h=el.height;
      ctx.clearRect(0,0,w,h);
      ctx.save();ctx.translate(w/2,h/2);
      const scale=Math.min(w*.27,h*.41)*s.expansion;
      ctx.scale(scale,scale);
      ctx.rotate(-.2+.1*Math.sin(time)+progress*.23);
      ctx.globalCompositeOperation="lighter";
      for(let k=0;k<120;k++){
        const u=k/120;
        const glow=(.1+.65*Math.pow(Math.cos(u*10),12))*s.glow*(.3+z);
        ctx.strokeStyle=ctx.fillStyle="rgba(95,24,255,"+glow+")";
        ctx.lineWidth=mode===0?.013:.003;
        ctx.beginPath();
        for(let j=0;j<=300;j++){
          const a=j*Math.PI/150, r=1+.39*Math.cos(a*3+u+time*.2)+.4*(u-.5);
          const x=r*Math.cos(a*2)+.47*Math.cos(4*a+u*3+time*.4);
          const y=.7*r*Math.sin(2*a+u*1.7)+(.15+.15*s.warp*z)*Math.cos(7*a+u*3+time*.4);
          if(mode===1)ctx.rect(x,y,.009,.009);else ctx.lineTo(x,y);
        }
        if(mode===1)ctx.fill();else ctx.stroke();
      }
      ctx.fillStyle="rgba(196,180,255,.62)";
      for(let i=0;i<300+2300*s.particles*z;i++) {
        const a=i*2.4+time*.38, r=.55+(i%173)*.009;
        ctx.fillRect(r*Math.cos(a),r*Math.sin(a)*.88,.007,.007);
      }
      ctx.restore();
    };
  }
  let renderer, surface=canvas;
  function init() {
    try {
      const gl=canvas.getContext("webgl",{antialias:true,alpha:true,powerPreference:"low-power"});
      if(gl)renderer=buildGL(gl);
    } catch(e){console.warn("GrimmLink visual",e.message);}
    if(!renderer){
      surface=canvas.cloneNode();
      canvas.replaceWith(surface);
      renderer=build2D(surface);
    }
  }
  let frame=0, timer=0, last=0, clock=0, x=0,y=0, visible=true, displayedProgress=0;
  let modeTimer=0, selectedMode=mode;
  let signature="", animateUntil=0;
  function paint(now) {
    frame=0;
    if(!visible || document.hidden || $("overview").hidden || !stage.clientWidth)return;
    const state=stage.dataset.state,dt=Math.min(.15,Math.max(0,(now-last)/1000));
    const values=signal(state,dt);
    const targetProgress=Number(stage.dataset.progress) || 0, intensity=Number(energy.value)/100;
    displayedProgress += (targetProgress-displayedProgress)*(still.checked ? 1 : 1-Math.exp(-dt/.7));
    if(!renderer)init();
    const ratio=Math.min(window.devicePixelRatio||1,1.6,1900/stage.clientWidth);
    const w=Math.round(stage.clientWidth*ratio), h=Math.round(stage.clientHeight*ratio);
    if(surface.width!==w||surface.height!==h){surface.width=w;surface.height=h;}
    if(!still.checked && last)clock+=dt*values.speed;
    last=now;
    renderer(clock,values,intensity,displayedProgress,still.checked?0:x,still.checked?0:y,state);
    const pulse=!still.checked ? (.006+.023*values.amplitude)*Math.sin(clock*3)*intensity : 0;
    title.style.setProperty("--kinetic",1+pulse);
    stage.style.setProperty("--glow",String(.45+.48*values.amplitude*intensity));
    const working = state==="sync" || state==="scan";
    if(!still.checked && values.speed && (working || now<animateUntil))
      timer=setTimeout(invalidate,working ? 16 : 50);
  }
  function invalidate(){
    clearTimeout(timer);
    if(!frame)frame=requestAnimationFrame(paint);
  }
  function choose(index) {
    if (index !== selectedMode) {
      selectedMode=index;
      clearTimeout(modeTimer);
      if (still.checked || !visible || document.hidden || $("overview").hidden || !renderer) {
        mode=index;
        surface.style.opacity="1";
      } else {
        // Fade through the change so switching geometry never cuts abruptly.
        surface.style.transition="opacity 180ms ease-in-out";
        surface.style.opacity="0";
        modeTimer=setTimeout(()=>{mode=selectedMode;invalidate();surface.style.opacity="1";},180);
      }
    }
    $("visualAuto").setAttribute("aria-pressed",String(automatic));
    document.querySelectorAll("[data-visual]").forEach((el,i)=> {
      el.setAttribute("aria-pressed",String(!automatic && selectedMode===i));
      el.onclick=()=>{automatic=false;save("mode",modes[i]);choose(i);};
    });
    invalidate();
  }
  $("visualAuto").onclick=()=>{automatic=true;save("mode","auto");choose(Math.max(0,modes.indexOf(stage.dataset.visualActivity)));};
  function controls(show){
    $("effects").hidden=!show;
    $("motion").setAttribute("aria-expanded",String(show));
  }
  $("motion").onclick=()=>controls($("effects").hidden);
  document.addEventListener("pointerdown",e=>{if(!e.target.closest(".visual-tools"))controls(false);});
  still.onchange=()=>{save("still",String(still.checked));invalidate();};
  energy.oninput=()=>{save("intensity",energy.value);invalidate();};
  function expand(on){
    stage.classList.toggle("expanded",on);
    for(const node of document.querySelectorAll(".workspace,#libraries,footer,.skip,#fileNotice"))node.inert=on;
    $("expand").title=on?(english?"Exit fullscreen":"ออกจากภาพเต็มจอ"):(english?"Fullscreen":"แสดงเต็มจอ");
    $("expand").setAttribute("aria-label",$("expand").title);
    invalidate();
  }
  $("expand").onclick=()=>expand(!stage.classList.contains("expanded"));
  document.addEventListener("gl-collapse",()=>expand(false));
  document.addEventListener("keydown",e=>{
    if(e.key!=="Escape" || $("syncDialog").open)return;
    if(!$("effects").hidden){controls(false);$("motion").focus();}
    else if(stage.classList.contains("expanded")){expand(false);$("expand").focus();}
  });
  stage.addEventListener("pointermove",e=>{
    if(still.checked||e.pointerType==="touch")return;
    const bounds=stage.getBoundingClientRect();
    x=.24*((e.clientX-bounds.left)/bounds.width-.5);
    y=.23*((e.clientY-bounds.top)/bounds.height-.5);
    invalidate();
  });
  stage.onpointerleave=()=>{x=y=0;invalidate();};
  document.addEventListener("gl-signal",()=>{
    const {state,progress,scan,sync,write,visualActivity}=stage.dataset;
    const next=[state,progress,scan,sync,write,visualActivity].join(":");
    if(signature===next)return;
    signature=next;
    if(automatic) choose(Math.max(0,modes.indexOf(visualActivity)));
    animateUntil=performance.now()+7000;
    invalidate();
  });
  document.addEventListener("gl-view",()=>{if($("overview").hidden)expand(false);invalidate();});
  document.addEventListener("visibilitychange",invalidate);
  new ResizeObserver(invalidate).observe(stage);
  new IntersectionObserver(entries=>{visible=entries[0].isIntersecting;invalidate();}).observe(stage);
  animateUntil=performance.now()+7000;
  choose(automatic ? Math.max(0,modes.indexOf(stage.dataset.visualActivity)) : mode);
})();
