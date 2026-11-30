# Magic's "lef read" only prints a message for a file it cannot open
foreach lef [lrange $argv 6 7] {
    if {![file readable $lef]} {
        puts stderr "Cannot read $lef"
        exit 1
    }
    lef read $lef
}
exit 0
