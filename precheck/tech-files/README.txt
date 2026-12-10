## SKY130

- sky130A_mr.drc:
  from https://github.com/chipfoundry/cf-precheck revision 08f559e30a4e18f5dfcb1144f5ebaeee542360a6
- pin_label_purposes_overlapping_drawing.rb.drc from https://github.com/chipfoundry/mpw_precheck revision f6b9c3d3f00694f96dce8444149449b4719180f0
- zeroarea.rb.drc from https://github.com/chipfoundry/mpw_precheck revision 4fd5283b124e931c9e71219f47270075176f84e2
- nwell_urpm.drc from https://open-source-silicon.slack.com/archives/C05FW1VMY5A/p1729112262642699?thread_ts=1728921677.220509&cid=C05FW1VMY5A

Extra rules which sky130A_mr.drc does not cover:
- nwell_hvtp.drc: minimum width of hvtp AND nwell (0.38um)
- nwell_lvtn.drc: minimum enclosure of lvtn by nwell (0.38um, lvtn.10, including touching edges)
- sky130_special_cl.drc: rules from the foundry's special_CL_checks.drc:
  hvi width (0.84um), hvntm spacing after cutting out p-taps grown by 0.185um (0.7um)
  and width of diff + tap (cfom, 0.17um).

## IHP

sg13g2_mr.lydrc:
  from https://github.com/IHP-GmbH/TO_Apr2025 revision 772a369f3ceabc2c6e1eba57d91ae755682c8323
  with the following minimum density rules disabled:
  - M1.j, M2.j, M3.j, M4.j, M5.j
  - M1Fil.h, M2Fil.h, M3Fil.h, M4Fil.h, M5Fil.h

## IHP and gf180mcuD

pin_label.drc: pins and pin labels must be over the drawing of their metal,
  like pin_label_purposes_overlapping_drawing.rb.drc does for sky130A layers.
  The layer table of each PDK is in the deck; precheck selects it with -rd tech=<PDK>.
