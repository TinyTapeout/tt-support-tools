# Magic's "lef read" only prints a message for a file it cannot open
foreach lef [lrange $argv 6 7] {
    if {![file readable $lef]} {
        puts stderr "Cannot read $lef"
        exit 1
    }
    lef read $lef
}

set toplevel [lindex $argv 8]
if {[lsearch -exact [cellname list allcells] $toplevel] < 0} {
    puts stderr "Macro $toplevel not found in [lindex $argv 7]"
    exit 1
}

# Shapes beyond SIZE are not in the GDS, but the shuttle flow still routes around
# them and checks them for overlaps against its own metal.
load $toplevel
select top cell
lassign [box values] lx by rx ty
lassign [property FIXED_BBOX] size_lx size_by size_rx size_ty
if {$lx < $size_lx || $by < $size_by || $rx > $size_rx || $ty > $size_ty} {
    set um [cif scale out]
    puts [format "LEF shapes extend to (%.3f, %.3f) - (%.3f, %.3f), outside the macro SIZE (%.3f, %.3f) - (%.3f, %.3f)" \
        [expr {$lx * $um}] [expr {$by * $um}] [expr {$rx * $um}] [expr {$ty * $um}] \
        [expr {$size_lx * $um}] [expr {$size_by * $um}] [expr {$size_rx * $um}] [expr {$size_ty * $um}]]
    exit 1
}
exit 0
