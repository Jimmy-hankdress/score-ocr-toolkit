# Third-Party Licenses

本產品整合的第三方元件與授權標示。商業散布前之法律評估狀態見各節。

## homr（五線譜 OMR 引擎）

- 版本：0.7.1（transformer checkpoint 509、segmentation segnet_308）
- 來源：https://github.com/liebharc/homr （PyPI: `homr`）
- 用途：五線譜圖片 → MusicXML 辨識，以獨立子程序（`homr --no-title`）執行，
  本產品不 import、不連結 homr 程式碼。
- 程式碼授權：AGPL-3.0（套件 `License-Expression: AGPL-3.0`，
  `licenses/LICENSE` 為 AGPL-3.0 全文）。官方 `LICENSE_FAQ.md` 指出：
  以獨立程序／服務執行可形成清楚分離；商業使用須自行承擔法律風險，
  上游不提供商業授權。
- 模型權重授權：依套件內 `LICENSE_FAQ.md`（2026-10 查核）「The weights are
  published under the AGPL as well」——權重以 AGPL-3.0 發布。
  （2026-12-10 查證：PyPI 套件內未見 CC BY-SA 標示；以隨權重散布之
  LICENSE_FAQ 為準。）
- 訓練資料血統（LICENSE_FAQ 表格，節錄）：
  - Segmentation：DeepScoresV2（CC BY 4.0）
  - Transformer：OpenScore Lieder／StringQuartets（CC0）、GrandStaff
    （下載來源未標示；Hugging Face 副本 MIT）、Camera-PrIMuS
    （下載來源未標示；Hugging Face 副本 CC BY-NC 4.0，非商業）、
    PDMX `no_license_conflict` 子集（CC BY 4.0）、MuseTrainer library
    （無授權檔，repo 自述 public domain）。
  - FAQ 明載：迄今所有 transformer checkpoint 均包含 PrIMuS 訓練資料；
    「資料集授權是否延伸至權重」為未決法律問題。
- 風險與義務：
  - 訓練資料血統之律師書面評估為商業散布前必要條件（董事長決策 D009），
    尚未完成前不得對外商業散布含 HOMR 權重之版本。
  - 本地執行不觸發 AGPL 網路條款；若未來提供雲端服務須重新評估。
  - 標題偵測（RapidOCR）已以 `--no-title` 停用，不散布其模型。
- 標示：產品內引擎說明顯示「Uses homr (Optical Music Recognition),
  licensed under AGPL-3.0. See THIRD_PARTY_LICENSES.md。」

## 稀疏系統解碼頭（D012，本產品自製）

- 元件：`runtime/homr-sparse/`（包裝器 `homr_sparse_wrapper.py`、混合仲裁
  `sparse_hybrid.py`、ONNX 模型 `head_memkv.onnx`／`head_step.onnx`）。
- 模型來源：解碼頭由本公司以**全自製合成資料**（程式化生成之 lead-sheet
  與鋼琴譜影像＋標註，見 FINETUNE_PILOT_REPORT.md）訓練；HOMR 編碼器
  權重凍結沿用，未以任何第三方資料集微調。合成資料之字體渲染使用
  Verovio 內建音樂字體（Bravura／Leland／Petaluma，SIL OFL）產生訓練
  影像，不散布字體檔本身。
- 授權血統說明：解碼頭權重本身不含第三方訓練資料；但推論路徑仍使用
  HOMR 編碼器、segnet 與解碼器（AGPL-3.0 權重，訓練資料含
  Camera-PrIMuS 等），故上節 HOMR 血統風險與 D009 律師評估義務不變，
  商業散布前仍須完成。稀疏頭為未來以自有資料重訓完整模型之第一步，
  不宣稱已消除 HOMR 血統問題。
- 執行方式：與 HOMR 同屬獨立子程序（包裝器以 `--no-title` 介面被呼叫，
  內部呼叫 homr 套件）；產品本體不 import homr 程式碼，分離方式不變。
- 模型檔（ONNX 二進位）僅存本機，不入 git 倉庫（`.gitignore` 排除）；
  散布時須連同本授權標示一併提供。

## 其他

- Tesseract OCR（Apache-2.0）：簡譜／文字 OCR，系統或隨包執行檔。
- OpenCV（Apache-2.0）、ONNX Runtime（MIT）：影像處理與 CNN 推論。
- PyMuPDF（AGPL-3.0 或商業授權）：PDF 轉圖。商業散布前須一併納入
  律師評估（AGPL 義務或購買商業授權）。
