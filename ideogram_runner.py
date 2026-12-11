"""Run the installed Ideogram with actual sampler step notifications."""
import runpy
from pathlib import Path
from ideogram4.modeling_ideogram4_6 import Ideogram4_6Transformer

original_forward = Ideogram4_6Transformer.forward
step = 0

def progress_forward(self, *args, **kwargs):
    global step
    result = original_forward(self, *args, **kwargs)
    step += 1
    print(f'IDEOGRAM_STEP:{step}/12', flush=True)
    return result

Ideogram4_6Transformer.forward = progress_forward
runpy.run_path(str(Path(__file__).with_name('low_vram.py')), run_name='__main__')
