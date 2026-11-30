# Sourced by install_ruby_audio.sh and install_ruby_sensors.sh (needs $here; run as root).
# Sets $vendor to an extracted vendor_a tree, from the first of:
#   1. VENDOR_DIR, an already-extracted tree;
#   2. the copy of Google's vendor_a kept by an earlier run (see 4);
#   3. this laptop's factory `super` partition (read, never written);
#   4. Google's Ruby recovery image (~5.5 GB download, tools/fetch_ruby_vendor.py). The
#      369 MiB vendor_a.img is kept in /var/cache/ruby-vendor so it is downloaded once.
vendor_cache=/var/cache/ruby-vendor/vendor_a.img
if [ -n "${VENDOR_DIR:-}" ]; then
    vendor=$VENDOR_DIR
else
    work=$(mktemp -d -p /var/tmp)
    trap 'rm -rf "$work"' EXIT
    vendor=$work/vendor
    vendor_extract() {
        rm -rf "$vendor"; mkdir "$vendor"
        fsck.erofs --extract="$vendor" --no-preserve "$1" >/dev/null 2>&1
    }
    super=$(lsblk -rno PATH,PARTLABEL | awk '$2 == "super" {print $1}')
    if [ -s "$vendor_cache" ] && vendor_extract "$vendor_cache"; then
        echo "Using the vendor_a kept from an earlier download ($vendor_cache)."
    elif [ -b "$super" ] && lpunpack -p vendor_a "$super" "$work" && vendor_extract "$work/vendor_a.img"; then
        :
    else
        # A super left mid-way through a virtual A/B merge holds an inconsistent vendor_a.
        echo "This laptop's vendor_a is missing or unusable (unmerged Android update); fetching it from Google's recovery image (~5.5 GB download)."
        rm -f "$work/vendor_a.img"
        mkdir -p "${vendor_cache%/*}"
        # vendor_a is 369 MiB; room for the image and its extracted tree.
        free=$(df -Pk "${vendor_cache%/*}" | awk 'NR == 2 {print $4}')
        [ "$free" -ge 1048576 ] || { echo "Need 1 GiB free in /var; $((free / 1024)) MiB available" >&2; exit 1; }
        # Downloaded under another name, so an interrupted run never leaves a partial cache.
        python3 -I "$here/fetch_ruby_vendor.py" --output "$vendor_cache.part"
        vendor_extract "$vendor_cache.part" || { rm -f "$vendor_cache.part"; echo 'The downloaded vendor_a does not extract' >&2; exit 1; }
        mv "$vendor_cache.part" "$vendor_cache"
        echo "Kept $vendor_cache (369 MiB): later runs will not download it again. It is safe to delete."
    fi
fi
