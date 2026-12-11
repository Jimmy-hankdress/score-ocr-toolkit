# models — CNN 簡譜數字分類器

## jianpu_digit_cnn.onnx

小型 CNN（Conv16-Pool-Conv32-Pool-FC96-FC9，輸入 1×28×20 灰階字形），
類別 0–7 為簡譜數字、8 為 reject（非數字字形，如 TAB 數字、譜線碎片、字母）。
由 `app/omr/digit_cnn.py` 以 ONNX Runtime（CPU）推論，整合於
`app/omr/jianpu.py` 的 `recognize_digit`：CNN 高信心（≥0.70）直接採用並
短路 Tesseract 逐字呼叫；reject 高信心回傳空；其餘退回 Tesseract＋模板路徑，
最後以 CNN 結果救援空結果。模型或 onnxruntime 缺失時引擎自動退回舊路徑。

## 訓練資料來源與授權（零付費）

1. **合成字型渲染**（`training/gen_synthetic.py`）：使用系統開源字型渲染數字
   0–7 與 reject 字形，加入切變、旋轉、減時線/高低音點/小節線干擾、雜訊與斷筆增廣。
   字型授權：DejaVu（Bitstream Vera 授權，自由使用與散布）、Liberation 與
   Noto Sans/Serif（SIL Open Font License 1.1）。
2. **基準集真實字形**（`training/extract_glyphs.py`）：自本 repo `samples/`
   範例照片以引擎幾何管線切出字形，與人工標註 ground truth 對齊標註；
   誤檢字形標為 reject。照片為專案既有範例，僅供本專案模型訓練。
3. **切分防洩漏**：真實字形以頁為單位切分，IMG_5701.JPG 整頁留作驗證、
   不進訓練；checkpoint 以「真實數字正確率與合成驗證正確率平均」選取。

## 訓練框架

NumPy 手寫 im2col 卷積訓練（`training/train_cnn.py`，Adam、兩階段
合成預訓練→混合微調），以 ONNX（opset 13）匯出（`training/export_onnx.py`）。
選擇理由：PyTorch CPU 來源於訓練環境下載失敗；NumPy（BSD）＋onnxruntime（MIT）
皆為免費開源，且與產品既有相依一致。訓練全程 CPU、零付費。

## 重現步驟

```bash
# 於 score-ocr-toolkit-test-env/benchmark/cnn/ 執行（路徑依該目錄結構）
python gen_synthetic.py      # 合成資料 → synthetic.npz
python extract_glyphs.py     # 真實字形 → real_glyphs.npz（需 Tesseract）
python train_cnn.py          # 訓練 → cnn_weights.npz / train_metrics.json
python export_onnx.py        # 匯出 → jianpu_digit_cnn.onnx
cp jianpu_digit_cnn.onnx <repo>/models/
```
