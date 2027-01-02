use super::Config;

const HEADER: &str = "server: ''\napi_key: ''\nhandlers:";

#[test]
fn handler_id_orders_and_retries() {
    for seed in 0..10 {
        let id = format!("p{}", 29 + seed);
        let other = format!("p{}", 30 + seed);
        for action in 0..50 {
            let current = format!("c{action}");
            let next = format!("c{}", action + 1);
            check_order(&id, &other, &current, &next);
            check_order(&id, &other, &next, &current);
        }
    }
}

fn check_order(id: &str, other: &str, first: &str, second: &str) {
    let yaml = |second_id: &str| {
        format!("{HEADER} {{{id}: {{command: {first}}}, {second_id}: {{command: {second}}}}}")
    };
    let duplicate = yaml(id);
    let error = serde_yaml::from_str::<Config>(&duplicate).unwrap_err();
    assert_eq!(
        error.to_string(),
        format!("handlers: duplicate entry with key {id:?} at line 3 column 11"),
        "{duplicate}"
    );

    let distinct = yaml(other);
    let interrupted = distinct.strip_suffix("}}").unwrap();
    assert!(
        serde_yaml::from_str::<Config>(interrupted).is_err(),
        "{interrupted}"
    );

    let config: Config = serde_yaml::from_str(&distinct).unwrap();
    assert_eq!(config.handlers.len(), 2, "{distinct}");
    assert_eq!(config.handlers[id].command, first, "{distinct}");
    assert_eq!(config.handlers[other].command, second, "{distinct}");
}

#[test]
fn checks_ids_before_deserializing_the_repeated_handler() {
    let yaml = format!(
        "{HEADER}\n  first: {{command: a}}\n  other: {{command: b}}\n  'first': {{command: c, timeout: 0s}}"
    );
    let error = serde_yaml::from_str::<Config>(&yaml).unwrap_err();
    assert!(
        error
            .to_string()
            .contains(r#"duplicate entry with key "first""#),
        "{error}"
    );

    let distinct = yaml.replace("'first'", "third");
    let error = serde_yaml::from_str::<Config>(&distinct).unwrap_err();
    assert!(error.to_string().contains("invalid timeout"), "{error}");
}
