#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
转写质量评测：字错率 CER / 词错率 WER
用法:
  python eval_cer.py --ref ref.txt --hyp output/xxx.txt [--lang zh]

CER = (替换 + 删除 + 插入) / 参考文本字数
中文按字符计，英文按空格分词计。
"""
import argparse
import os
import re
import sys
import unicodedata

PUNCT = set("，。、；：？！“”‘’（）《》〈〉【】…—·,.;:?!\"'()[]{}<>-—~`@#$%^&*_+=|\\/")


def normalize(text: str, lang: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    if lang.startswith("zh"):
        text = "".join(ch for ch in text if ch not in PUNCT and not ch.isspace())
    else:
        text = re.sub(r"[^a-z0-9']+", " ", text).strip()
    return text


def levenshtein(ref: list, hyp: list):
    """返回 (距离, 替换, 删除, 插入)"""
    n, m = len(ref), len(hyp)
    prev = list(range(m + 1))
    # 记录操作类型用于分解
    bt = []
    for i in range(1, n + 1):
        cur = [i] + [0] * m
        row = []
        for j in range(1, m + 1):
            cost = 0 if ref[i - 1] == hyp[j - 1] else 1
            sub = prev[j - 1] + cost
            dele = prev[j] + 1
            ins = cur[j - 1] + 1
            best = min(sub, dele, ins)
            cur[j] = best
            row.append("S" if best == sub and cost else ("D" if best == dele else ("I" if best == ins else "=")))
        bt.append(row)
        prev = cur
    dist = prev[m]

    # 回溯统计
    i, j = n, m
    s = d = ins_n = 0
    while i > 0 and j > 0:
        op = bt[i - 1][j - 1]
        if op == "=":
            i -= 1; j -= 1
        elif op == "S":
            s += 1; i -= 1; j -= 1
        elif op == "D":
            d += 1; i -= 1
        else:
            ins_n += 1; j -= 1
    d += i
    ins_n += j
    return dist, s, d, ins_n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ref", required=True, help="参考文本文件")
    ap.add_argument("--hyp", required=True, help="转写结果文件")
    ap.add_argument("--lang", default="zh", help="zh 或 en")
    args = ap.parse_args()

    for p in (args.ref, args.hyp):
        if not os.path.isfile(p):
            sys.exit(f"文件不存在: {p}")

    ref_raw = open(args.ref, encoding="utf-8").read()
    hyp_raw = open(args.hyp, encoding="utf-8").read()
    ref = normalize(ref_raw, args.lang)
    hyp = normalize(hyp_raw, args.lang)

    units = list(ref) if args.lang.startswith("zh") else ref.split()
    hyps = list(hyp) if args.lang.startswith("zh") else hyp.split()
    dist, s, d, ins = levenshtein(units, hyps)
    total = max(len(units), 1)

    print(f"参考长度: {len(units)} {'字' if args.lang.startswith('zh') else '词'}")
    print(f"识别长度: {len(hyps)}")
    print(f"替换 {s} | 删除 {d} | 插入 {ins} | 总编辑距离 {dist}")
    print(f"CER/WER: {dist / total * 100:.2f}%")
    print(f"准确率  : {(1 - dist / total) * 100:.2f}%")


if __name__ == "__main__":
    main()
