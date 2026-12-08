# 构建入口：所有编译产物（.aux/.log/.bbl/.pdf）统一落在 build/
#
#   make          编译出 build/main_cn.pdf
#   make clean    清空 build/

LATEX := xelatex -interaction=nonstopmode -halt-on-error
OUT   := build
NAME  := main_cn

.PHONY: all clean

all: $(OUT)/$(NAME).pdf

$(OUT)/$(NAME).pdf: $(NAME).tex refs.bib | $(OUT)
	$(LATEX) -output-directory=$(OUT) $(NAME).tex
	@if grep -q '\\citation' $(OUT)/$(NAME).aux; then \
		bibtex $(OUT)/$(NAME); \
	else \
		echo "（正文暂无 \\cite，跳过 bibtex）"; \
	fi
	$(LATEX) -output-directory=$(OUT) $(NAME).tex
	$(LATEX) -output-directory=$(OUT) $(NAME).tex

$(OUT):
	mkdir -p $(OUT)

clean:
	rm -rf $(OUT)
