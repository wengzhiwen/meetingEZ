# 第三方 VAD 资产

浏览器端说话检测用的 Silero VAD。放在仓库里而不走 CDN：音源设备所在的网络未必能
稳定访问 jsDelivr，而 VAD 加载失败会直接影响断句。

| 文件 | 来源 | 许可证 |
|---|---|---|
| `bundle.min.js`、`vad.worklet.bundle.min.js` | `@ricky0123/vad-web@0.0.31` | ISC |
| `silero_vad_v6.onnx` | `@ricky0123/vad-web@0.0.31`（Silero VAD v6） | MIT |
| `ort.wasm.min.js`、`ort-wasm-simd-threaded.{wasm,mjs}` | `onnxruntime-web@1.22.0` | MIT |

升级时三者一起换，并跑一遍 `tests/e2e/`。
