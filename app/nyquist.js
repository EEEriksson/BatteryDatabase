// Plot signed complex impedance without changing the source arrays.
const nyquist = (() => {
  // Regions are in displayed impedance units. Only projection flips the screen Y direction.
  function range(x0,x1,y0,y1,equal) {
    const dx=x1-x0, dy=y1-y0
    if(!(dx>0 && dy>0 && Number.isFinite(dx) && Number.isFinite(dy))) return null
    return {cx:x0+dx/2,cy:y0+dy/2,dx,dy,equal}
  }
  function project(region,frame) {
    const {cx,cy,equal}=region, {left,top,w,h}=frame
    const units=Math.max(region.dx/w,region.dy/h)
    const dx=equal ? w*units : region.dx, dy=equal ? h*units : region.dy
    const x=v=>left+w/2+(v-cx)/dx*w
    const y=v=>top+h/2-(v-cy)/dy*h
    const unproject=p=>({x:cx+(p.x-left-w/2)/w*dx,y:cy-(p.y-top-h/2)/h*dy})
    return {cx,cy,dx,dy,equal,...frame,x,y,unproject}
  }
  function navigate(view,from,to,factor) {
    const anchor=view.unproject(from)
    const {left,top,w,h,equal}=view, dx=view.dx/factor, dy=view.dy/factor
    return {cx:anchor.x-(to.x-left-w/2)/w*dx, cy:anchor.y+(to.y-top-h/2)/h*dy,dx,dy,equal}
  }
  const clamp=(n,min,max)=>Math.min(max,Math.max(min,n))
  function gesture([a,b]) {
    return b ? {x:(a.x+b.x)/2,y:(a.y+b.y)/2,distance:Math.max(1,Math.hypot(a.x-b.x,a.y-b.y))}
      : {...a,distance:1}
  }
  function selection({left,top,w,h},start,at) {
    const x=clamp(at.x,left,left+w), y=clamp(at.y,top,top+h)
    return {x:Math.min(start.x,x),y:Math.min(start.y,y),
      width:Math.abs(start.x-x),height:Math.abs(start.y-y)}
  }
  function boxRange(view,box) {
    if(Math.min(box.width,box.height)<5) return null
    const a=view.unproject(box), b=view.unproject({x:box.x+box.width,y:box.y+box.height})
    return range(a.x,b.x,b.y,a.y,view.equal)
  }
  function tickStep(unitsPerPixel,spacing) {
    const target=unitsPerPixel*spacing
    const power=10**Math.floor(Math.log10(target))
    return ([1,2,2.5,5,10].find(v=>v*power>=target) || 10)*power
  }
  async function matchingTests(filters,request,signal,onProgress) {
    const params=new URLSearchParams(filters)
    params.set('comparison_only','true')
    params.set('limit','100')
    const matches=new Map()
    // Use the last ID as the cursor rather than scanning a growing offset.
    while(true){
      signal.throwIfAborted()
      const {tests,has_more}=await request('/tests?'+params,{signal})
      signal.throwIfAborted()
      for(const test of tests) matches.set(test.pair_id,test)
      onProgress(matches.size)
      if(!has_more) break
      const after=tests.at(-1)?.pair_id
      if(!after || after<=(params.get('after_id') || '')) throw Error('Could not advance through the matching tests.')
      params.set('after_id',after)
    }
    return [...matches.values()].sort((a,b)=>(b.measured_at || '').localeCompare(a.measured_at || ''))
  }

  // Keep a small, tab-local cache of signed samples. Each pair ID identifies an immutable upload.
  function spectrumCache(maxPoints=250000,maxFiles=512) {
    const files=new Map()
    let size=0
    return {
      get(id){
        const data=files.get(id)
        if(data){files.delete(id);files.set(id,data)}
        return data
      },
      set(id,data){
        if(files.has(id)) size-=files.get(id).real.length
        files.delete(id)
        files.set(id,data)
        size+=data.real.length
        while(size>maxPoints || files.size>maxFiles){
          const oldest=files.keys().next().value
          size-=files.get(oldest).real.length
          files.delete(oldest)
        }
      }
    }
  }
  const stopLoading=Symbol('stop')
  async function readSpectra(tests,request,signal,onProgress,cache) {
    const entries=[], failures=[], missing=[]
    for(const [index,test] of tests.entries()){
      const data=cache?.get(test.pair_id)
      if(data) entries.push({index,test,data})
      else missing.push({index,test})
    }
    let stopped=''
    const progress=()=>onProgress(entries.length+failures.length,tests.length)
    progress()
    // One outstanding request at a time, including on very large selections.
    for(let start=0;start<missing.length;start+=8){
      const batch=missing.slice(start,start+8)
      try{
        signal.throwIfAborted()
        let spectra
        if(tests.length===1){
          const id=tests[0].pair_id
          spectra=[{pair_id:id,data:await request('/tests/'+id+'/impedance',{signal})}]
        }else{
          const params=new URLSearchParams(batch.map(({test})=>['pair_id',test.pair_id]))
          spectra=(await request('/spectra?'+params,{signal})).spectra
        }
        signal.throwIfAborted()
        if(spectra.length!==batch.length || batch.some(({test},i)=>test.pair_id!==spectra[i].pair_id))
          throw Error('Unexpected spectrum response. Please retry.')
        for(const [i,{index,test}] of batch.entries()){
          const {data,error}=spectra[i]
          if(data){
            entries.push({index,test,data})
            cache?.set(test.pair_id,data)
          }else failures.push({index,test,message:error || 'Spectrum unavailable'})
        }
        progress()
      }catch(error){
        if(signal.reason!==stopLoading) signal.throwIfAborted()
        // A busy reader, disconnect or server failure should stop the queue, not generate a retry storm.
        stopped=signal.reason===stopLoading ? 'Loading stopped.' : error.message || 'Spectrum unavailable.'
        break
      }
    }
    entries.sort((a,b)=>a.index-b.index)
    return {entries,failures,stopped}
  }
  function seriesColor(index) {
    const palette=['#275ad2','#c34c18','#008570','#8b40b6','#b32668','#887007','#11779a','#526173']
    return palette[index] || 'hsl('+Math.round(index*137.508%360)+' 65% 38%)'
  }
  function prepareSpectra(entries,comparing) {
    // Use a single conversion for all traces, even when some would use mΩ on their own.
    let max=0
    for(const {data} of entries)
      for(let i=0;i<data.real.length;i++) max=Math.max(max,Math.abs(data.real[i]),Math.abs(data.imag[i]))
    const factor=max>0 && max<1 ? 1000 : 1
    const series=entries.map(({test,data,index})=>{
      const {real,imag,frequency_hz:freq}=data
      const lo=!comparing && freq && Math.min(...freq), hi=!comparing && freq && Math.max(...freq)
      const gradient=!comparing && lo>0 && hi>lo
      const ink=comparing ? seriesColor(index) : color(.35)
      const label=comparing ? (index+1)+' · '+(test.label || test.experiment_name) : null
      // Reuse the signed arrays. Only build a point object for an inspection or a small SVG.
      const x=i=>real[i]*factor, y=i=>-imag[i]*factor
      const extremes=[
        {x:Math.min(...real)*factor,y:-Math.max(...imag)*factor},
        {x:Math.max(...real)*factor,y:-Math.min(...imag)*factor}
      ]
      return {test,length:real.length,x,y,extremes,color:ink,label,gradient,lo,hi,visible:true,
        point(i){
          return {x:x(i),y:y(i),freq:freq?.[i],sample:i+1,label,trace:this,
            color:gradient ? color((Math.log(freq[i])-Math.log(lo))/(Math.log(hi)-Math.log(lo))) : ink}
        }
      }
    })
    return {unit:factor===1?'Ω':'mΩ',series}
  }
  // Four bytes per visible sample lets keyboard navigation and hover find its trace in constant time.
  function visiblePoints(active){
    const length=active.reduce((count,s)=>count+s.length,0)
    const ids=new Uint32Array(length)
    let start=0
    active.forEach((s,id)=>{
      s.start=start
      ids.fill(id,start,start+s.length)
      start+=s.length
    })
    return {length,traceAt:i=>active[ids[i]],at(i){
      const s=active[ids[i]]
      return s.point(i-s.start)
    }}
  }
  function spectrumBounds(points) {
    let x0=Infinity, x1=-Infinity, y0=Infinity, y1=-Infinity
    for(const {x,y} of points){
      x0=Math.min(x0,x); x1=Math.max(x1,x)
      y0=Math.min(y0,y); y1=Math.max(y1,y)
    }
    const span=Math.max(x1-x0,y1-y0) || Math.max(1,Math.abs(x0),Math.abs(y0))
    const bounds={dx:Math.max(x1-x0,span*.05)/.91,dy:Math.max(y1-y0,span*.05)/.91,
      cx:x0+(x1-x0)/2,cy:y0+(y1-y0)/2,equal:true}
    const scale=Math.max(bounds.dx,bounds.dy)
    if(!Number.isFinite(scale*100) || scale/100000===0)
      throw Error('This spectrum is outside the displayable range.')
    return bounds
  }
  if(typeof document==='undefined'){
    module.exports={project,navigate,range,gesture,selection,boxRange,readSpectra,prepareSpectra,spectrumBounds,
      matchingTests,spectrumCache,stopLoading,visiblePoints}
    return
  }

  const byId = id => document.getElementById(id)
  const plot = byId('plot'), panel = byId('spectrum'), status = byId('plotStatus')
  const detail = byId('detail')
  const cache=spectrumCache(), stop=byId('stopPlot')
  const legend=byId('plotLegend'), issues=byId('plotIssues')
  const legendSize=12
  let legendOffset=0
  const axisForm=byId('axisForm'), inputs=axisForm.querySelectorAll('input[type=number]')
  const pointers=new Map()
  let controller, series, points, unit, bounds, minSpan, maxSpan, region, view, frame, marker, chosen, pending, boxStart

  function svg(tag, attributes, parent=plot, text) {
    const node = document.createElementNS('http://www.w3.org/2000/svg',tag)
    for (const [k,v] of Object.entries(attributes)) node.setAttribute(k,v)
    if (text !== undefined) node.textContent = text
    parent.append(node)
    return node
  }
  const fmt = (n, precision=6) => String(+n.toPrecision(precision)).replace('-', '−')
  const hz = n => n >= 1000 ? fmt(n/1000)+' kHz' : fmt(n)+' Hz'
  function color(t) {
    const low=[101,64,200], mid=[33,111,208], high=[0,132,117]
    const [a,b,x] = t < .5 ? [low,mid,t*2] : [mid,high,t*2-1]
    return 'rgb('+a.map((v,i)=>Math.round(v+(b[i]-v)*x)).join(',')+')'
  }

  function inside({x,y}) {
    const {left,top,w,h}=frame
    return x>=left && x<=left+w && y>=top && y<=top+h
  }
  const center=()=>({x:frame.left+frame.w/2,y:frame.top+frame.h/2})
  const pixel=p=>({x:view.x(p.x),y:view.y(p.y)})
  const binSize=24
  function nearest(at) {
    const {x,y,left,top,w,h,bins}=view
    let best=Infinity, index=-1
    function check(i){
      const s=points.traceAt(i), sample=i-s.start, px=x(s.x(sample)), py=y(s.y(sample))
      if(px<left || px>left+w || py<top || py>top+h) return
      const distance=(at.x-px)**2+(at.y-py)**2
      if(distance<best || (distance===best && i<index)){best=distance; index=i}
    }
    if(bins){
      // Start near the last selection. Skip a whole bin only if no point in it can be closer.
      check(chosen)
      for(const bin of bins.cells.values()){
        const dx=Math.max(0,Math.abs(at.x-bin.x)-binSize/2)
        const dy=Math.max(0,Math.abs(at.y-bin.y)-binSize/2)
        if(dx*dx+dy*dy>best) continue
        for(let i=bin.head;i!==-1;i=bins.next[i]) check(i)
      }
    }else{
      for(let i=0;i<points.length;i++) check(i)
    }
    return index
  }
  function inspect(index) {
    if(index<0){
      marker.setAttribute('visibility','hidden')
      byId('reading').textContent='No points in view. Use Fit to show the full spectrum.'
      plot.setAttribute('aria-label','Nyquist diagram. No points in view.')
      return
    }
    chosen=index
    const point=points.at(index)
    marker.setAttribute('visibility','visible')
    marker.setAttribute('transform','translate('+view.x(point.x)+' '+view.y(point.y)+')')
    marker.setAttribute('fill',point.color)
    const fields=[
      point.freq==null ? ['Point',point.sample] : ['Frequency',hz(point.freq)],
      ['Re(Z)',fmt(point.x)+' '+unit], ['−Im(Z)',fmt(point.y)+' '+unit]
    ]
    if(point.label) fields.unshift(['Test',point.label])
    byId('reading').replaceChildren(...fields.map(([name,value])=>{
      const field=document.createElement('span'), label=document.createElement('b')
      if(name==='Test') field.style.color=point.color
      label.textContent=name
      field.append(label,String(value))
      return field
    }))
    plot.setAttribute('aria-label','Nyquist diagram. '+fields.map(f=>f.join(' ')).join(', '))
  }

  function layout() {
    const width=plot.clientWidth
    if (!points || width<120 || !detail.open) return
    const small=width<420, left=small?68:86, top=13, w=width-left-(small?26:34)
    const heightLimit=Math.max(285,Math.min(450,window.innerHeight-395))
    const h=detail.classList.contains('plotLarge') ? Math.max(220,plot.clientHeight-top-49)
      : Math.round(Math.min(w,heightLimit,Math.max(175,w*bounds.dy/bounds.dx)))
    const height=h+top+49
    frame={left,top,w,h,width,height,small}
    plot.setAttribute('viewBox','0 0 '+width+' '+height)
    plot.style.height=height+'px'
    plot.style.fontSize=small?'10px':'12px'
    setRegion(region)
  }
  function setRegion(next) {
    const changed=region!==next
    region=next
    view=project(region,frame)
    // Opening the form can temporarily shorten the expanded plot. Keep the original limits.
    if(changed && !axisForm.hidden && !axisForm.contains(document.activeElement)) fillAxes()
    if(!pending) pending=requestAnimationFrame(draw)
  }
  function zoomLimits() {
    return {min:Math.max(view.dx,view.dy)/maxSpan,max:Math.min(view.dx,view.dy)/minSpan}
  }
  // Large comparisons draw all samples without serializing millions of SVG coordinates.
  // Canvas occupies the data rectangle only. Axes, cursor and gestures stay in SVG.
  function drawDense(trace,rect,canvas){
    canvas ??= document.createElement('canvas')
    const ctx=canvas.getContext('2d')
    if(!ctx) return false
    const {w,h,left,top,x,y}=view
    const ratio=Math.min(window.devicePixelRatio || 1,2)
    const width=Math.round(w*ratio), height=Math.round(h*ratio)
    if(canvas.width!==width) canvas.width=width
    if(canvas.height!==height) canvas.height=height
    canvas.style.cssText='display:block;width:100%;height:100%'
    svg('foreignObject',rect,trace).append(canvas)
    ctx.setTransform(width/w,0,0,height/h,0,0)
    ctx.clearRect(0,0,w,h)
    ctx.lineJoin=ctx.lineCap='round'
    const columns=Math.floor(w/binSize)+1
    // Reuse a single four-byte link per sample across pans.
    points.links ??= new Int32Array(points.length)
    const cells=new Map(), next=points.links
    view.bins={cells,next}
    let index=0
    for(const s of series){
      if(!s.visible) continue
      const dots=new Path2D()
      ctx.beginPath()
      for(let i=0;i<s.length;i++){
        const px=x(s.x(i))-left, py=y(s.y(i))-top
        ctx.lineTo(px,py)
        if(px>=0 && px<=w && py>=0 && py<=h){
          dots.moveTo(px,py)
          dots.lineTo(px+.01,py)
          const col=Math.floor(px/binSize), row=Math.floor(py/binSize), key=row*columns+col
          let bin=cells.get(key)
          if(!bin){
            bin={x:left+(col+.5)*binSize,y:top+(row+.5)*binSize,head:-1}
            cells.set(key,bin)
          }
          next[index]=bin.head
          bin.head=index
        }
        index++
      }
      ctx.strokeStyle=s.color
      ctx.globalAlpha=.7
      ctx.lineWidth=1.2
      ctx.stroke()
      ctx.globalAlpha=1
      ctx.lineWidth=4.5
      ctx.stroke(dots)
    }
    return true
  }
  function draw() {
    pending=null
    if(!view || !detail.open) return
    const {cx,cy,dx,dy,equal,x,y,w,h,left,top,height,small}=view
    const canvas=plot.querySelector('canvas')
    plot.replaceChildren()
    const grid=svg('g',{'stroke-width':1})
    const text=(x,y,label,extra={})=>svg('text',{x,y,'text-anchor':'middle',...extra},plot,label)
    function ticks(center,span,step,vertical){
      const start=Math.ceil((center-span/2)/step)
      const count=Math.floor((center+span/2)/step)-start+1
      for(let i=0;i<count && i<40;i++){
        const v=(start+i)*step, pixel=vertical?y(v):x(v)
        const line=vertical ? {x1:left,x2:left+w,y1:pixel,y2:pixel} : {x1:pixel,x2:pixel,y1:top,y2:top+h}
        svg('line',{...line,stroke:v===0?'#889db5':'#e4e9f1'},grid)
        const label=fmt(v,10)
        const fit=label.length>6 ? {textLength:small?40:46,lengthAdjust:'spacingAndGlyphs'} : {}
        if(vertical) text(left-7,pixel+4,label,{'text-anchor':'end',...fit})
        else text(pixel,top+h+17,label,fit)
      }
    }
    const step=tickStep(dx/w,small?46:52)
    ticks(cx,dx,step,false)
    ticks(cy,dy,equal ? step : tickStep(dy/h,38),true)
    text(left+w/2,height-5,'Re(Z) ('+unit+')',{'font-weight':600})
    text(0,0,'−Im(Z) ('+unit+')',{transform:'translate(12 '+(top+h/2)+') rotate(-90)','font-weight':600})
    const rect={x:left,y:top,width:w,height:h}
    svg('rect',{...rect,stroke:'#d6e0ea','stroke-width':1})
    svg('rect',rect,svg('clipPath',{id:'nyquistWindow'}))
    const trace=svg('g',{'clip-path':'url(#nyquistWindow)',stroke:'none'})
    // Keep the per-frequency SVG colors for single tests (at most 10,000 points).
    if(points.length<=30000 || !drawDense(trace,rect,canvas)) for(const s of series){
      if(!s.visible) continue
      const markers=new Map(), line=[]
      for(let i=0;i<s.length;i++){
        const p=s.point(i)
        const pos=pixel(p), coords=pos.x.toFixed(2)+','+pos.y.toFixed(2)
        line.push(coords)
        if(inside(pos)) markers.set(p.color,(markers.get(p.color)||'')+'M'+coords+'h.01')
      }
      svg('polyline',{points:line.join(' '),stroke:s.label?s.color:'#5775b8','stroke-width':1.2,'stroke-opacity':.7},trace)
      for(const [stroke,d] of markers) svg('path',{d,stroke,'stroke-width':4.5,'stroke-linecap':'round'},trace)
    }
    marker=svg('circle',{r:5.5,stroke:'white','stroke-width':2},trace)
    const limits=zoomLimits()
    byId('fitPlot').disabled=region===bounds
    byId('zoomOut').disabled=limits.min>=1-1e-9
    byId('zoomIn').disabled=limits.max<=1+1e-9
    byId('scaleNotice').hidden=equal
    inspect(inside(pixel(points.at(chosen))) ? chosen : nearest(center()))
  }

  function fillAxes() {
    const {cx,cy,dx,dy,equal}=view
    const limits=[cx-dx/2,cx+dx/2,cy-dy/2,cy+dy/2]
    inputs.forEach((input,i)=>input.value=String(+limits[i].toPrecision(12)))
    byId('equalAxes').checked=equal
    byId('axisError').textContent=''
  }
  function showAxes(open) {
    axisForm.hidden=!open
    byId('editAxes').setAttribute('aria-expanded',String(open))
    if(open) fillAxes()
  }
  byId('editAxes').onclick=()=>showAxes(axisForm.hidden)
  axisForm.oninput=()=>{byId('axisError').textContent=''}
  axisForm.onsubmit=event=>{
    event.preventDefault()
    const next=range(...Array.from(inputs,input=>input.valueAsNumber),byId('equalAxes').checked)
    const error=byId('axisError')
    if(!next){
      error.textContent='Each maximum must be greater than its minimum.'
      return
    }
    if(Math.min(next.dx,next.dy)<minSpan ||
       Math.max(next.dx,next.dy,Math.abs(next.cx-bounds.cx),Math.abs(next.cy-bounds.cy))>maxSpan){
      error.textContent='Choose a range closer to the spectrum. Each span must be between '+
        fmt(minSpan)+' and '+fmt(maxSpan)+' '+unit+'.'
      return
    }
    showAxes(false)
    setRegion(next)
    plot.focus({preventScroll:true})
  }
  function expand(large) {
    detail.classList.toggle('plotLarge',large)
    const button=byId('expandPlot')
    button.title=large ? 'Shrink diagram' : 'Expand diagram'
    button.setAttribute('aria-label',button.title)
    button.replaceChildren(icon(large?'shrink':'expand'))
    detail.scrollTop=0
    layout()
  }
  byId('expandPlot').onclick=()=>expand(!detail.classList.contains('plotLarge'))
  detail.addEventListener('cancel',event=>{
    if(detail.classList.contains('plotLarge') && !detail.classList.contains('comparing')){
      event.preventDefault()
      expand(false)
    }
  })

  function move(from,to,factor) {
    const {min,max}=zoomLimits()
    setRegion(navigate(view,from,to,clamp(factor,Math.min(min,1),Math.max(max,1))))
  }
  function zoom(factor) {
    const point=pixel(points.at(chosen))
    move(factor>1 && inside(point) ? point : center(),center(),factor)
  }
  function fit() {
    setRegion(bounds)
    if(!axisForm.hidden) fillAxes()
  }
  byId('zoomIn').onclick=()=>zoom(1.5)
  byId('zoomOut').onclick=()=>zoom(1/1.5)
  byId('fitPlot').onclick=fit
  plot.onkeydown=event=>{
    if(!view || event.ctrlKey || event.altKey || event.metaKey) return
    const delta={ArrowLeft:-1,ArrowDown:-1,ArrowUp:1,ArrowRight:1}[event.key]
    if(event.key==='+' || event.key==='=') zoom(1.5)
    else if(event.key==='-') zoom(1/1.5)
    else if(event.key==='0') fit()
    else if(delta){
      chosen=clamp(chosen+delta,0,points.length-1)
      const point=pixel(points.at(chosen))
      if(!inside(point)) move(point,center(),1)
      else if(!pending) inspect(chosen)
    }else return
    event.preventDefault()
  }
  function local(event) {
    const rect=plot.getBoundingClientRect()
    return {x:event.clientX-rect.left,y:event.clientY-rect.top}
  }
  plot.addEventListener('wheel',event=>{
    const at=local(event)
    if(!view || pointers.size || !inside(at)) return
    event.preventDefault()
    const delta=event.deltaY*(event.deltaMode===1 ? 16 : event.deltaMode===2 ? frame.h : 1)
    move(at,at,Math.exp(clamp(-delta*.0025,-.7,.7)))
  },{passive:false})
  plot.ondblclick=event=>{if(view && inside(local(event))) fit()}

  plot.onpointerdown=event=>{
    const at=local(event)
    if(!view || event.button!==0 || !inside(at) || pointers.size>=2 || boxStart) return
    plot.setPointerCapture(event.pointerId)
    pointers.set(event.pointerId,at)
    if(event.shiftKey && pointers.size===1) boxStart=at
    else plot.classList.add('dragging')
    if(pointers.size===1 && !pending) inspect(nearest(at))
  }
  plot.onpointermove=event=>{
    if(!view) return
    const at=local(event)
    if(!pointers.has(event.pointerId)){
      if(!pending && !pointers.size && inside(at)){
        const index=nearest(at)
        if(index!==chosen && index>=0) inspect(index)
      }
      return
    }
    if(boxStart){
      byId('zoomBox')?.remove()
      svg('rect',{...selection(frame,boxStart,at),id:'zoomBox',fill:'#3954d620',stroke:'#3954d6','stroke-width':1})
      return
    }
    const from=gesture(pointers.values())
    pointers.set(event.pointerId,at)
    const to=gesture(pointers.values())
    if(from.x===to.x && from.y===to.y && from.distance===to.distance) return
    move(from,to,to.distance/from.distance)
  }
  plot.onpointerup=plot.onpointercancel=plot.onlostpointercapture=event=>{
    if(!pointers.delete(event.pointerId)) return
    if(!pointers.size) plot.classList.remove('dragging')
    if(!boxStart) return
    const box=selection(frame,boxStart,local(event))
    boxStart=null
    byId('zoomBox')?.remove()
    if(event.type!=='pointerup') return
    const next=boxRange(view,box)
    if(next && Math.min(next.dx,next.dy)>=minSpan) setRegion(next)
  }

  new ResizeObserver(()=>{
    if(points && (plot.clientWidth!==frame?.width || plot.clientHeight!==frame?.height)) layout()
  }).observe(plot)
  window.addEventListener('resize',layout)

  function updateLegend(activeCount){
    for(const s of series.slice(legendOffset,legendOffset+legendSize)){
      s.button.setAttribute('aria-pressed',String(s.visible))
      s.button.disabled=s.visible && activeCount===1
      s.focus.disabled=!s.visible
    }
  }
  function updateVisible(){
    const active=series.filter(s=>s.visible)
    const next=spectrumBounds(active.flatMap(s=>s.extremes))
    const previous=points?.at(chosen)
    points=visiblePoints(active)
    chosen=previous?.trace.visible ? previous.trace.start+previous.sample-1 : 0
    // Keep a manual zoom when toggling curves unless it would leave an empty plot.
    if(!view || region===bounds || !active.some(s=>{
      for(let i=0;i<s.length;i++) if(inside({x:view.x(s.x(i)),y:view.y(s.y(i))})) return true
      return false
    })) region=next
    bounds=next
    const count=points.length.toLocaleString()+' points'
    if(!legend.hidden){
      updateLegend(active.length)
      status.textContent=active.length+' of '+series.length+' visible · '+count+
        (series.length>1 ? ' · Click a label to toggle a curve or the magnifier to zoom to it' : '')
    }else status.textContent=count+(series[0].gradient?' · Color by frequency':'')
    layout()
  }
  function legendPage(offset){
    for(const s of series.slice(legendOffset,legendOffset+legendSize)) s.button=s.focus=null
    legendOffset=offset
    legend.replaceChildren()
    legend.scrollTop=0
    byId('legendNav').hidden=series.length<=legendSize
    byId('legendPrev').disabled=offset===0
    byId('legendNext').disabled=offset+legendSize>=series.length
    byId('legendCount').textContent='Labels '+(offset+1)+'–'+Math.min(series.length,offset+legendSize)+' of '+series.length
    for(const s of series.slice(offset,offset+legendSize)){
      const item=document.createElement('div')
      const button=document.createElement('button'), time=document.createElement('span')
      button.style.setProperty('--series',s.color)
      button.title=s.test.experiment_name
      time.textContent=s.test.time
      button.append(document.createElement('i'),s.label,time)
      button.onclick=()=>{
        s.visible=!s.visible
        updateVisible()
      }
      s.button=button
      const focus=document.createElement('button')
      focus.title='Zoom to test '+s.label+' · '+s.test.time
      focus.setAttribute('aria-label',focus.title)
      focus.append(icon('zoom'))
      focus.onclick=()=>{
        chosen=s.start
        setRegion(spectrumBounds(s.extremes))
      }
      s.focus=focus
      item.append(button,focus)
      legend.append(item)
    }
    updateLegend(series.filter(s=>s.visible).length)
  }
  byId('legendPrev').onclick=()=>legendPage(legendOffset-legendSize)
  byId('legendNext').onclick=()=>legendPage(legendOffset+legendSize)
  function display(entries,comparing){
    const prepared=prepareSpectra(entries,comparing)
    unit=prepared.unit
    series=prepared.series
    const {gradient,lo,hi}=series[0]
    byId('frequencyKey').hidden=!gradient
    if(gradient){
      byId('lowFreq').textContent=hz(lo)
      byId('highFreq').textContent=hz(hi)
    }
    legend.hidden=!comparing
    if(comparing) legendPage(0)
    axisForm.querySelectorAll('label span').forEach(label=>label.textContent=unit)
    byId('plotBody').hidden=byId('plotTools').hidden=false
    updateVisible()
    const scale=Math.max(bounds.dx,bounds.dy)
    minSpan=scale/100000
    maxSpan=scale*100
  }

  function reset(){
    controller?.abort()
    controller=null
    points=series=region=view=frame=boxStart=marker=null
    pointers.clear()
    plot.replaceChildren()
    legend.replaceChildren()
    issues.replaceChildren()
    byId('reading').replaceChildren()
    plot.classList.remove('dragging')
    showAxes(false)
    stop.hidden=byId('legendNav').hidden=legend.hidden=byId('plotBody').hidden=byId('plotTools').hidden=true
    byId('scaleNotice').hidden=true
  }
  detail.addEventListener('close',()=>{
    if(!detail.open){
      reset()
      detail.classList.remove('comparing')
      if(detail.classList.contains('plotLarge')) expand(false)
    }
  })
  stop.onclick=()=>controller?.abort(stopLoading)
  async function load(tests,request,comparing){
    reset()
    if(comparing || detail.classList.contains('plotLarge')) expand(comparing)
    panel.hidden=!comparing && (tests[0].record_kind==='run_end' || !/\.mat$/i.test(tests[0].data_filename))
    if(panel.hidden) return
    controller=new AbortController()
    const {signal}=controller
    stop.hidden=!comparing
    try {
      const {entries,failures,stopped}=await readSpectra(tests,request,signal,(n,total)=>{
        status.textContent=comparing ? 'Loading spectra · '+n.toLocaleString()+' of '+total.toLocaleString()+' processed' : 'Reading impedance data…'
      },cache)
      if(controller?.signal!==signal || !detail.open) return
      stop.hidden=true
      if(stopped && comparing){
        const remaining=tests.length-entries.length-failures.length
        issues.textContent=stopped+' '+remaining.toLocaleString()+' tests left unread. Compare again to retry.'
      }
      if(comparing) for(const {test,index,message} of failures){
        const row=document.createElement('div')
        row.textContent=(index+1)+' · '+test.experiment_name+' — '+message
        issues.append(row)
      }
      if(entries.length) display(entries,comparing)
      else status.textContent=comparing ? 'No spectra loaded.' : stopped || failures[0].message
    }catch(error){
      if(controller?.signal!==signal || !detail.open) return
      stop.hidden=byId('legendNav').hidden=legend.hidden=byId('plotBody').hidden=byId('plotTools').hidden=true
      status.textContent=error.message || 'Spectrum unavailable'
    }
  }
  return {
    matchingTests,
    show:(test,request)=>load([test],request,false),
    compare:(tests,request)=>load(tests,request,true)
  }
})()
