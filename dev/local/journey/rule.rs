use aberration_guest::prelude::*;

#[derive(Serialize, Deserialize)]
pub struct Flow {
    relative: bool,
    low: u32,
}

impl Component for Flow {
    fn card() -> Card {
        Card {
            title: "Cooling flow".into(),
            description: "Compare an absolute flow limit with a persistent speed-relative deficit.".into(),
            role: Role::Rule,
            category: "flow".into(),
            version: env!("CARGO_PKG_VERSION").into(),
            inputs: ["flow", "speed", "pressure"].into_iter()
                .map(|name| port(name, name, PortType::Features, Shape::PerFeature)).collect(),
            outputs: vec![port("fired", "Low flow", PortType::Event, Shape::PerFeature)],
            settings: vec![SettingSpec {
                name: "relative".into(),
                description: "Use speed and require three consecutive deficits.".into(),
                kind: SettingKind::Integer(IntegerRange { min: 0, max: 1, default: 1 }),
            }],
            learns: false,
        }
    }

    fn init(settings: &Settings) -> Result<Self, Failure> {
        Ok(Self { relative: settings.integer("relative") == 1, low: 0 })
    }

    fn step(&mut self, tick: &Tick) -> Result<Outputs, Failure> {
        let (Some(flow), Some(speed), Some(_)) = (
            input_number(tick, 0)?, input_number(tick, 1)?, input_number(tick, 2)?
        ) else {
            self.low = 0;
            return Ok(vec![None]);
        };
        let limit = if self.relative { 0.034 * speed } else { 45.0 };
        self.low = if flow < limit { self.low.saturating_add(1) } else { 0 };
        let fired = self.low >= if self.relative { 3 } else { 1 };
        Ok(vec![fired.then(|| PortValue::Event(Event {
            reason: "Flow below limit".into(),
            strength: limit - flow,
        }))])
    }
}

component!(Flow);
