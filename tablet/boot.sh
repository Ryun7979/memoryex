#!/data/data/com.termux/files/usr/bin/sh
# Termux:Boot から起動時に呼ばれる。~/.termux/boot/ にコピーして使う。
# スリープ中に止められないようにしてから、定期実行の仕組み（crond）を起動する。
termux-wake-lock
crond
