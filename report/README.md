# 报告目录（中文版 IEEE 会议模板）

本目录由 `IEEE_Signal_Processing_Society_Conference___Workshop_Template.zip` 解压而来，
并在其基础上改出中文模板。

## 目录结构

| 路径 | 说明 |
|---|---|
| `main_cn.tex` | 中文报告模板，**只写了章节标题**，正文留空待填 |
| `refs.bib` | 参考文献库，按 IEEEtran.bst 格式填写 |
| `Makefile` | 构建入口，产物统一输出到 `build/` |
| `build/` | 编译产物（`main_cn.pdf` / `.aux` / `.log` / `.bbl`），可随时 `make clean` 重建 |
| `ieeeconf.tex` | 官方英文模板原文，保留作格式参考 |
| `ieeeconf.cls` / `IEEEtran.cls` / `IEEEtran.bst` | 官方样式文件，**不要修改** |

> 官方示例插图 `fig1.pdf` 已删除（中文模板不引用它）。因此 `ieeeconf.tex`
> 原样无法再编译，仅作参考阅读——需要时从压缩包重新解压即可。

## 编译

```bash
cd report
make            # 产出 build/main_cn.pdf
make clean      # 清空 build/
```

手动编译（等价）：

```bash
xelatex -output-directory=build main_cn.tex
bibtex  build/main_cn          # 正文加入 \cite 后再执行
xelatex -output-directory=build main_cn.tex
xelatex -output-directory=build main_cn.tex
```

必须使用 **XeLaTeX**：中文依赖 ctex + xeCJK 排版，pdfLaTeX 会失败。

## 字体说明

* 中文：Noto Serif CJK SC（本机 `/usr/share/fonts/opentype/noto/`）
* 西文：Latin Modern（LMRoman10 / LMSans10 / LMMono10，TeX Live 自带），
  与 `Sparse-Attention-Paper/Survey` 的英文字体一致；数学保持 Computer Modern。
  由于 fontconfig 没有索引 TeX Live 的字体，导言区按 OTF 文件名加载。
* 若仍出现 `Font shape TU/ptm/m/n undefined` 警告，是 IEEEtran 在 XeLaTeX 下
  请求 Times 度量的无害提示，不影响输出。
* 正文尚未出现 `\cite` 时，`make` 会自动跳过 bibtex，避免空引用报错。
