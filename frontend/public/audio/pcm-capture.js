/* global AudioWorkletProcessor, sampleRate, registerProcessor */
// Average consecutive input samples into mono PCM16 at 16 kHz. Fractional
// positions and partial 20 ms frames are retained across worklet callbacks.
class PcmCapture extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.threshold=options?.processorOptions?.vadRms??1480;
    this.window=[];
    this.port.onmessage=()=>{this.window=[];this.index=0;this.energy=0;};
    this.sum=0;this.weight=0;this.position=0;
    this.frame=new Int16Array(320);this.index=0;this.energy=0;
    this.ratio=sampleRate/16000;
  }
  process(inputs) {
    const channel=inputs[0]?.[0];
    if(!channel)return true;
    for(let i=0;i<channel.length;i++) {
      let rest=1;
      while(rest>1e-9) {
        const take=Math.min(rest,this.ratio-this.position);
        this.sum+=channel[i]*take;this.weight+=take;this.position+=take;rest-=take;
        if(this.position>=this.ratio-1e-9) {
          const value=Math.max(-1,Math.min(1,this.sum/this.weight));
          this.frame[this.index++]=Math.round(value*(value<0?32768:32767));
          this.energy+=this.frame[this.index-1]**2;this.sum=0;this.weight=0;this.position=0;
          if(this.index===320) {
            const pcm=this.frame.buffer;
            const rms=Math.sqrt(this.energy/320);
            let crossings=0;
            for(let j=1;j<320;j++)if((this.frame[j-1]<0)!==(this.frame[j]<0))crossings++;
            const candidate=rms>=this.threshold&&crossings>=4&&crossings<=130;
            this.window.push(Number(candidate));
            if(this.window.length>12)this.window.shift();
            const speech=candidate&&this.window.reduce((sum,n)=>sum+n,0)>=6;
            // Only the meter and idle clock are gated. ASR receives every frame.
            this.port.postMessage({pcm,level:speech?rms/32768:0,speech},[pcm]);
            this.frame=new Int16Array(320);this.index=0;this.energy=0;
          }
        }
      }
    }
    return true;
  }
}
registerProcessor('pcm-capture',PcmCapture);
