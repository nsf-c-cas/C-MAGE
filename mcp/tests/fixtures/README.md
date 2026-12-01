# Scientific fixture candidates

`molecule.png` is DECIMER's first expanded segment of the existing `examples/stage2_input/example_figure_01.png`. The source rectangle `[300, 53, 417, 196]` (xyxy, pixels) was recovered by exact registration of nonwhite crop pixels, accounting for the original OpenCV BGR → Pillow path. Model results still keep page/bounding-box provenance null because the normal public API does not save it.

`positive.pdf` embeds that complete figure on one page with Pillow at 150 DPI. VisualHeist continues to render PDFs at its original 200 DPI. The test requires actual positive detection; file content alone is not proof.

Hashes and generation details are in `provenance.json`. The agent inspected the crop visually: one substituted aminophenol with an R group. Human chemical-baseline review is pending. Tests check nonempty extraction, finite confidence, classification and parseable artifacts; they do not certify chemical correctness or approve generated predictions as ground truth. The first observed crop prediction is `*c1ccc(O)c(N)c1 |$R;;;;;;;;$|`; it is an observation, not an automatically approved answer key.
