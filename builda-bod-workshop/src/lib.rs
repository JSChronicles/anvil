//! Symmetric loading for a 45 lb bar with eight plate positions per sleeve.
const PAIRS: [usize; 6] = [90, 70, 50, 20, 10, 5];

// SAFETY: Unique symbol in this standalone wasm module. Only scalar arguments.
/// Return eight four-bit plate IDs, inside first, or -1 for impossible loads.
#[unsafe(no_mangle)]
pub extern "C" fn iron_load(total: u32) -> i32 {
    if !(45..=765).contains(&total) || !total.is_multiple_of(5) {
        return -1;
    }
    let target = (total as usize - 45) / 5;
    let mut counts = [9u8; 145];
    let mut plans = [0i32; 145];
    counts[0] = 0;
    for step in 1..=target {
        for (index, pair) in PAIRS.iter().enumerate() {
            if let Some(prev) = step.checked_sub(pair / 5)
                && counts[prev] + 1 < counts[step]
            {
                counts[step] = counts[prev] + 1;
                plans[step] = (plans[prev] << 4) | (index as i32 + 1);
            }
        }
    }
    if counts[target] > 8 {
        -1
    } else {
        plans[target]
    }
}

// SAFETY: Unique scalar export in this standalone wasm module.
/// Relative deflection at x from a symmetric pair of point loads.
/// Coordinates in metres from the centre. Assume supports at ±0.32 m,
/// constant stiffness, and a rigid sleeve starting at 0.66 m.
#[unsafe(no_mangle)]
pub extern "C" fn iron_drop(x: f64, position: f64, pounds: f64) -> f64 {
    let grip = 0.32;
    let shaft = x.min(0.66);
    let arm = position - grip;
    let beyond = (shaft - grip).max(0.0);
    let slope = arm * shaft - beyond.powi(2) / 2.0;
    pounds * (arm * shaft.powi(2) / 2.0 - beyond.powi(3) / 6.0 + (x - shaft) * slope)
}

#[test]
fn plans() {
    assert_eq!(iron_load(45), 0);
    assert_eq!(iron_load(225), 0x11);
    assert_eq!(iron_load(185), 0x31);
    assert_eq!(iron_load(165), 0x32);
    assert_eq!(iron_load(765), 0x11111111);
    for total in [0, 44, 226, 760, 770] {
        assert_eq!(iron_load(total), -1);
    }
    for total in 45..=765 {
        let mut plan = iron_load(total);
        if plan < 0 {
            continue;
        }
        let mut sum = 45;
        while plan > 0 {
            sum += PAIRS[(plan as usize & 15) - 1];
            plan >>= 4;
        }
        assert_eq!(sum, total as usize);
    }
}

#[test]
fn heavier_outside_bends_more() {
    let tip = |mass, pos| iron_drop(1.1, pos, mass);
    assert!(tip(45., 0.8) + tip(10., 0.7) > tip(10., 0.8) + tip(45., 0.7));
}
