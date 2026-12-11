"""Experimental 12 GB mode: materialize NF4 directly and swap encoder/transformer."""
import runpy, torch, bitsandbytes as bnb
import ideogram4.pipeline_ideogram4_6 as pipeline
from ideogram4.modeling_ideogram4_6 import Ideogram4_6Transformer, Ideogram4_6MRoPE
from ideogram4.quantized_loading import swap_linears_to_bnb4bit, is_bnb4bit_state_dict
original_encode = pipeline.Ideogram4_6Pipeline._encode_text

def build_then_offload(config, state_dict, device, dtype):
    state_dict = pipeline._fuse_diffusers_attention_keys(state_dict)
    if device.type != 'cuda' or not is_bnb4bit_state_dict(state_dict):
        raise ValueError('This low-memory launcher requires NF4 weights and CUDA')
    print('LOW_VRAM: constructing quantized model without full-precision allocation', flush=True)
    with torch.device('meta'):
        model = Ideogram4_6Transformer(config)
        swap_linears_to_bnb4bit(model, state_dict, compute_dtype=dtype)
    consumed = set()
    suffixes = ('.absmax', '.quant_map', '.nested_absmax', '.nested_quant_map')
    for name, tensor in state_dict.items():
        if '.quant_state.' in name or name.endswith(suffixes): continue
        parent_path, _, param_name = name.rpartition('.')
        parent = model.get_submodule(parent_path) if parent_path else model
        if not isinstance(parent._parameters.get(param_name), bnb.nn.Params4bit): continue
        stats = {k:v for k,v in state_dict.items() if k.startswith(name+'.')}
        consumed.add(name); consumed.update(stats.keys())
        parent._parameters[param_name] = bnb.nn.Params4bit.from_prequantized(data=tensor, quantized_stats=stats, requires_grad=False, device=device)
    remaining = {k:(v.to(device=device,dtype=dtype) if v.is_floating_point() else v.to(device=device)) for k,v in state_dict.items() if k not in consumed}
    missing, unexpected = model.load_state_dict(remaining, strict=False, assign=True)
    real_missing = [k for k in missing if k not in consumed]
    if real_missing or unexpected: raise RuntimeError(f'Checkpoint mismatch: missing={real_missing[:10]}, unexpected={unexpected[:10]}')
    rope = Ideogram4_6MRoPE(config.emb_dim // config.num_heads, config.rope_theta, config.mrope_section)
    model.rotary_emb.inv_freq = rope.inv_freq.to(device)
    leftovers = [name for name, p in model.named_parameters() if p.is_meta]
    if leftovers: raise RuntimeError(f'Unloaded parameters: {leftovers[:10]}')
    model.eval().to('cpu')
    torch.cuda.empty_cache()
    print('LOW_VRAM: transformer moved to RAM while loading the text encoder', flush=True)
    return model

def encode_then_swap(self, *args, **kwargs):
    if next(self.text_encoder.parameters()).device.type != self.device.type:
        self.conditional_transformer.to('cpu'); torch.cuda.empty_cache(); self.text_encoder.to(self.device)
    features = original_encode(self, *args, **kwargs)
    self.text_encoder.to('cpu'); torch.cuda.empty_cache(); self.conditional_transformer.to(self.device)
    print('LOW_VRAM: text encoder moved to RAM, transformer loaded on GPU', flush=True)
    return features
pipeline._build_transformer = build_then_offload
pipeline.Ideogram4_6Pipeline._encode_text = encode_then_swap
runpy.run_path(r'C:\AI\Ideogram46\source\ideogram4.6-main\run_inference.py', run_name='__main__')
