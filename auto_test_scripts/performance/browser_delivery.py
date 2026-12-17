"""Measure one browser scene through DOM controls, HTTP and animation frames."""
import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from artifact_path import external_output
from visible_playback import add_video_options, decoder_snapshot, video_inputs, video_settings


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root', type=Path, required=True)
    p.add_argument('--folder', type=Path, required=True)
    p.add_argument('--output', type=external_output, required=True)
    p.add_argument('--video', type=int, default=0, metavar='STREAMS')
    p.add_argument('--tiles', action='store_true', help='Sample each visible tile of the displayed image')
    p.add_argument('--window-size', type=int, nargs=2, metavar=('WIDTH', 'HEIGHT'),
                   help='CDP viewport in CSS pixels at 100%% scale (default 2560 1600 for --tiles)')
    add_video_options(p)
    args = p.parse_args()
    sys.path[:0] = [str(args.root.resolve()/'src'), str(Path(__file__).resolve().parents[1])]
    from mulimgviewer.browser.app import start, _standalone_browser
    from mulimgviewer.browser.browser_controls import BrowserSession
    from support.chromium import eventually, open_browser

    with tempfile.TemporaryDirectory() as tmp:
        os.environ['MULIMGVIEWER_PROFILE_DIR'] = tmp
        os.environ['MULIMGVIEWER_INDEX_CACHE'] = str(Path(tmp)/'indexes')
        (Path(tmp)/'userdef_config.json').write_text('{}', encoding='utf-8')
        session = BrowserSession(config_path=Path(tmp)/'session.json')
        with patch('webbrowser.open'):
            server = start(session)
        try:
            with open_browser(_standalone_browser(), Path(tmp)/'browser', 'http://'+server.address+'/') as browser:
                js = browser.evaluate
                if args.tiles or args.window_size:
                    width, height = args.window_size or (2560, 1600)
                    browser.call('Emulation.setDeviceMetricsOverride',dict(width=width,height=height,
                                 deviceScaleFactor=1,mobile=False))
                eventually(lambda: js("typeof inputs !== 'undefined' && inputs.has('interval')"),
                           'Settings did not initialize')
                options = dict(choice_input_mode=0, video_mode=False, row_col='1,1')
                paths = [str(args.folder.resolve())]
                if args.video:
                    files, rates = video_inputs(args, args.video)
                    paths = list(map(str, files))
                    fps = max(rates)
                    _, cols, settings = video_settings(args, rates)
                    options.update(settings, choice_input_mode=2, video_mode=True)
                if args.tiles:
                    if not args.video:
                        raise ValueError('--tiles requires a video grid')
                    width, height = args.tile_size
                    js(f'window.tileCount={args.video};window.colCount={cols};'
                       f'window.tileWidth={width};window.tileHeight={height}')
                    js("""window.tileTrace=[];
                       const probe=document.createElement('canvas');
                       probe.width=tileCount*8;probe.height=8;
                       const cx=probe.getContext('2d',{willReadFrequently:true});
                       window.sampleTiles=()=>{
                         const r=img.getBoundingClientRect(),stageRect=stage.getBoundingClientRect();
                         if(tileScene || img.naturalWidth!==colCount*tileWidth ||
                            img.naturalHeight!==Math.ceil(tileCount/colCount)*tileHeight)
                           return {error:'unexpected canvas',size:canvasPixels()};
                         for(let i=0;i<tileCount;i++)
                           cx.drawImage(img,Math.floor((i%colCount+.5)*tileWidth)-4,
                             Math.floor((Math.floor(i/colCount)+.5)*tileHeight)-4,8,8,i*8,0,8,8);
                         const bytes=cx.getImageData(0,0,probe.width,8).data;
                         const hashes=new Array(tileCount).fill(2166136261);
                         for(let y=0;y<8;y++)for(let x=0;x<probe.width;x++){
                           const i=x>>3,offset=4*(y*probe.width+x);
                           for(let c=0;c<3;c++)hashes[i]=Math.imul(hashes[i]^bytes[offset+c],16777619)>>>0;
                         }
                         const rgb=Array.from({length:tileCount},(_,i)=>{
                           const center=4*(4*probe.width+i*8+4);
                           return Array.from(bytes.slice(center,center+3));
                         });
                         return {hashes,rgb,page:Number(pageSlider.value)-1,
                            visible:!document.hidden && r.left>=stageRect.left && r.top>=stageRect.top &&
                            r.right<=stageRect.right+1 && r.bottom<=stageRect.bottom+1};
                       };""")
                js("""window.trace=[];window.actions=[];performance.setResourceTimingBufferSize(10000);
                    window.traceStart=performance.now();
                    function watch(){
                      if(revision && trace.at(-1)?.[0]!==revision){
                        trace.push([revision,performance.now()-traceStart,img.naturalWidth,img.naturalHeight]);
                        if(window.sampleTiles)tileTrace.push(sampleTiles());
                      }
                      requestAnimationFrame(watch)
                    } requestAnimationFrame(watch);""")
                # Use the same command helper, draft values and presentation loop as the Open control.
                payload = json.dumps(dict(paths=paths, settings=options))
                result = js("command('open',"+payload+").then(()=>true,e=>e.message)")
                if result is not True:
                    raise RuntimeError(result)
                eventually(lambda: js('trace.length>0'), 'No visible revision', timeout=50)
                verified_pages = []
                supply_samples = []
                if args.video:
                    js("actions.push(performance.now()-traceStart);el('play').click()")
                    start = time.perf_counter()
                    deadline = start + args.seconds
                    while time.perf_counter() < deadline:
                        def production():
                            video = session.video_pipeline
                            wall_rate = getattr(video._playback_pacer, 'observed_fps', None)
                            return [video.supply_period(), video._compute_buffer_depth(), session.play_interval(),
                                    wall_rate(time.perf_counter()) if wall_rate else None]
                        supply_samples.append([time.perf_counter()-start, *session.call(production)])
                        time.sleep(max(0., min(.2, deadline-time.perf_counter())))
                    js("actions.push(performance.now()-traceStart);if(playing)el('play').click()")
                    pipeline = session.call(lambda: decoder_snapshot(session.video_pipeline))
                else:
                    for step in range(20):
                        count = js("trace.length")
                        if step < 10:
                            page = int(js("el('page').value")) + 1
                            js("actions.push(performance.now()-traceStart);el('next').click()")
                        else:
                            page = 1 + (step * 7919) % int(js("pageCount"))
                            js(f"actions.push(performance.now()-traceStart);command('seek',{{page:{page}}})")
                        eventually(lambda: js(f"trace.length>{count}"), 'Next page was not painted')
                        rev = js('trace.at(-1)[0]')
                        published, batch = session.call(lambda: (session.revision,session.presented_batch))
                        if (rev, page) != (published, batch+1):
                            raise AssertionError(f'Painted revision {rev} did not identify page {page}')
                        verified_pages.append(page)
                data = js(r"""({frames:trace, actions, userAgent:navigator.userAgent, viewport:[innerWidth,innerHeight],
                    device_scale:devicePixelRatio, display_size:[surface.offsetWidth,surface.offsetHeight],
                    requests:performance.getEntriesByType('resource').filter(e=>/\/(state|frame\/\d+)$/.test(e.name))
                    .map(e=>[e.name.split('/').slice(3).join('/'),e.startTime-traceStart,e.duration,e.transferSize])})""")
                data.update(paths=paths, settings=options, verified_pages=verified_pages)
                if args.tiles:
                    # trace and tileTrace share the same animation callback.
                    # Ignore any later callback between the two CDP reads.
                    tiles = js('tileTrace')[:len(data['frames'])]
                    data.update(tiles=tiles)
                if args.video:
                    data.update(pipeline=pipeline, supply_samples=supply_samples, source_fps=fps, fps=rates)
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(data), encoding='utf-8')
        finally:
            server.shutdown()
            server.server_close()
            session.close()


if __name__ == '__main__':
    main()
