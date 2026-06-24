#!/usr/bin/env bash
set -Eeuo pipefail

FFMPEG=${FFMPEG:-/opt/danmaku-burner/bin/ffmpeg}
FFPROBE=${FFPROBE:-/opt/danmaku-burner/bin/ffprobe}

if (( $# < 1 || $# > 2 )); then
    echo "usage: $0 INPUT_DIR [OUTPUT_DIR]" >&2
    exit 2
fi

input_dir=$1
output_dir=${2:-"$input_dir/720p"}

[[ -d "$input_dir" ]] || { echo "input directory not found: $input_dir" >&2; exit 1; }
[[ -x "$FFMPEG" ]] || { echo "ffmpeg not found: $FFMPEG" >&2; exit 1; }
[[ -x "$FFPROBE" ]] || { echo "ffprobe not found: $FFPROBE" >&2; exit 1; }

mkdir -p "$output_dir"
shopt -s nullglob
inputs=("$input_dir"/*.flv)
(( ${#inputs[@]} > 0 )) || { echo "no FLV files found in $input_dir" >&2; exit 1; }

for index in "${!inputs[@]}"; do
    input=${inputs[$index]}
    name=${input##*/}
    stem=${name%.flv}
    output="$output_dir/$name"
    temp="$output_dir/.$stem.tmp.flv"
    source_xml="${input%.flv}.xml"
    output_xml="$output_dir/$stem.xml"

    if [[ -s "$output" ]]; then
        probe=$($FFPROBE -v error -select_streams v:0 \
            -show_entries stream=codec_name,width,height,r_frame_rate \
            -of csv=p=0 "$output" 2>/dev/null || true)
        if [[ "$probe" == h264,1280,720,30/1 ]]; then
            echo "[$((index + 1))/${#inputs[@]}] skip valid output: $output"
            [[ ! -f "$source_xml" ]] || cp -p "$source_xml" "$output_xml"
            continue
        fi
    fi

    rm -f -- "$temp"
    echo "[$((index + 1))/${#inputs[@]}] compress: $input"
    "$FFMPEG" -hide_banner -y -i "$input" \
        -map 0:v:0 -map '0:a?' \
        -vf 'fps=30,scale=-2:720:flags=lanczos' \
        -c:v libx264 -preset veryfast -crf 23 -pix_fmt yuv420p \
        -c:a copy -f flv "$temp"

    probe=$($FFPROBE -v error -select_streams v:0 \
        -show_entries stream=codec_name,width,height,r_frame_rate \
        -of csv=p=0 "$temp")
    [[ "$probe" == h264,1280,720,30/1 ]] || {
        echo "unexpected output stream: $probe" >&2
        exit 1
    }

    mv -f -- "$temp" "$output"
    [[ ! -f "$source_xml" ]] || cp -p "$source_xml" "$output_xml"
    echo "[$((index + 1))/${#inputs[@]}] done: $output"
done

echo "all 720p conversions completed: $output_dir"
