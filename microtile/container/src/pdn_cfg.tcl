# LibreLane's power grid plus one pair of straps on the horizontal layer, to tie the
# vertical stripes over the two slot columns and the channel together where no rows
# run above the slots (OpenROAD's cut_rows drops rows closer to a macro than an endcap
# row on each side of a cell row). PDN_MULTILAYER would add the straps as pins too.
source $::env(SCRIPTS_DIR)/openroad/common/pdn_cfg.tcl

add_pdn_stripe \
    -grid stdcell_grid \
    -layer $::env(PDN_HORIZONTAL_LAYER) \
    -width $::env(PDN_HWIDTH) \
    -pitch $::env(PDN_HPITCH) \
    -offset $::env(PDN_HOFFSET) \
    -spacing $::env(PDN_HSPACING) \
    -starts_with POWER

add_pdn_connect \
    -grid stdcell_grid \
    -layers "$::env(PDN_VERTICAL_LAYER) $::env(PDN_HORIZONTAL_LAYER)"
