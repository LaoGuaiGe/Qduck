//! Fixed-shape FP32 evaluator for the five shipped XGO graphs on RISC-V.
//! Only the exact named ONNX files below have this operator order and layout.
//! Verify the bytes we actually parse, never a second read of the file.
use std::{io::Write, path::Path, process::{Command, Stdio}};
use super::{Observation, PolicyError, ACTION_LEN, OBS_LEN};

pub(super) struct Session {
    weights: Vec<f32>,
}

fn invalid(msg: impl ToString) -> PolicyError {
    PolicyError::Inference(msg.to_string())
}

fn verified(path: &Path) -> Result<Vec<u8>, PolicyError> {
    let digest = match path.file_name().and_then(|s| s.to_str()) {
        Some("xgoduck_getup_official_tspi_20261013.onnx") => "51f8cc27284ef64609132c5820680c066b7168ab11b3ae7ab41b40edec3af286",
        Some("xgoduck_pick_official_tspi_20261013.onnx") => "a3a96e70c17b23b9c8dcb615879439d19a6016a1b56384e4e04b6a4aaf73e8ee",
        Some("xgoduck_posture_14999_tspi.onnx") => "ae30370b726c6f5da234fce399f842928d2238ad2f988e256216015f71a23298",
        Some("xgoduck_roulade_official_tspi_20261013.onnx") => "dda8c2de482f90fa7d1cd148933dcecc98eb16d11f35d2e93c736b001d2837d8",
        Some("xgoduck_walk_original_signs_20261009.onnx") => "4a4d5c71d7b12c1a82a2324dd92ff03aebf5a9e59894ba48f2900bb043c19838",
        _ => return Err(invalid(format!("unsupported K230D graph: {}",path.display()))),
    };
    let raw = std::fs::read(path).map_err(invalid)?;
    if !(809000..811000).contains(&raw.len()) {return Err(invalid("wrong graph size"));}
    let mut sha = Command::new("/usr/bin/sha256sum")
        .stdin(Stdio::piped()).stdout(Stdio::piped()).spawn().map_err(invalid)?;
    let sent = sha.stdin.take().unwrap().write_all(&raw);
    let out = sha.wait_with_output().map_err(invalid)?;
    sent.map_err(invalid)?;
    if !out.status.success() || !out.stdout.starts_with(digest.as_bytes()) {
        return Err(invalid(format!("K230D graph checksum: {}",path.display())));
    }
    Ok(raw)
}

// TensorProto.name followed by raw_data (field 9, length-delimited).
fn tensor(raw: &[u8], key: &str, count: usize) -> Result<Vec<f32>, PolicyError> {
    let mut tag = key.as_bytes().to_vec();
    tag.push(0x4a);
    let mut bytes = count * 4;
    while bytes >= 128 {
        tag.push((bytes as u8 & 127) | 128);
        bytes >>= 7;
    }
    tag.push(bytes as u8);
    let start = raw.windows(tag.len()).position(|x| x == tag)
        .ok_or_else(|| invalid(format!("missing tensor {key}")))? + tag.len();
    let data = raw.get(start..start+count*4).ok_or_else(|| invalid("truncated tensor"))?;
    Ok(data.chunks_exact(4).map(|b| f32::from_le_bytes(b.try_into().unwrap())).collect())
}

pub(super) fn open(path: &Path) -> Result<Session, PolicyError> {
    let raw = verified(path)?;
    let mut weights = Vec::with_capacity(201813);
    let matrix = |name: &str, n: usize| -> Result<Vec<f32>, PolicyError> {
        let w = tensor(&raw, &format!("xgo_{name}_matrix"), n*n)
            .or_else(|_| tensor(&raw, &format!("deploy_{name}_matrix"), n*n))?;
        Ok((0..n*n).map(|i|w[i%n*n + i/n]).collect())
    };
    weights.extend(matrix("input",OBS_LEN)?);
    weights.extend(tensor(&raw,"obs_normalizer._mean",OBS_LEN)?);
    weights.extend(tensor(&raw,"onnx::Div_24",OBS_LEN)?);
    for (id,n,m) in [(0,OBS_LEN,512),(2,512,256),(4,256,128),(6,128,ACTION_LEN)] {
        weights.extend(tensor(&raw,&format!("mlp.{id}.weight"),n*m)?);
        weights.extend(tensor(&raw,&format!("mlp.{id}.bias"),m)?);
    }
    weights.extend(matrix("output",ACTION_LEN)?);
    Ok(Session { weights })
}

#[inline]
fn dot(row: &[f32], x: &[f32]) -> f32 {
    let mut sum = [0.0_f32;4];
    for (i, (&a,&b)) in row.iter().zip(x).enumerate() {
        sum[i%4] += a*b;
    }
    (sum[0]+sum[1])+(sum[2]+sum[3])
}

fn layer<'a>(w: &'a [f32], x: &[f32], y: &mut [f32], elu: bool) -> &'a [f32] {
    let (matrix, rest) = w.split_at(x.len()*y.len());
    let (bias, rest) = rest.split_at(y.len());
    for ((row,&b),v) in matrix.chunks_exact(x.len()).zip(bias).zip(y) {
        let z = dot(row,x)+b;
        *v = if elu && z < 0.0 {z.exp()-1.0} else {z};
    }
    rest
}

impl Session {
    pub(super) fn evaluate(&self, x: &[f32]) -> Result<[f32; ACTION_LEN], PolicyError> {
        if x.len()!=OBS_LEN || x.iter().any(|v|!v.is_finite()) {
            return Err(invalid("invalid observation"));
        }
        let (matrix,rest)=self.weights.split_at(OBS_LEN*OBS_LEN);
        let (mean,rest)=rest.split_at(OBS_LEN);
        let (div,w)=rest.split_at(OBS_LEN);
        let input:[f32;OBS_LEN]=std::array::from_fn(|i|
            (dot(&matrix[i*OBS_LEN..(i+1)*OBS_LEN],x)-mean[i])/div[i]);
        let mut a=[0.;512];
        let mut b=[0.;256];
        let mut c=[0.;128];
        let mut out=[0.;ACTION_LEN];
        let w=layer(w,&input,&mut a,true);
        let w=layer(w,&a,&mut b,true);
        let w=layer(w,&b,&mut c,true);
        let w=layer(w,&c,&mut out,false);
        let y:[f32;ACTION_LEN]=std::array::from_fn(|i|dot(&w[i*ACTION_LEN..(i+1)*ACTION_LEN],&out));
        if y.iter().any(|v|!v.is_finite()) {return Err(invalid("nonfinite action"));}
        Ok(y)
    }
}

pub(super) fn run(session: &mut Session, _: &Path, obs: &Observation)
    -> Result<[f32; ACTION_LEN], PolicyError> {
    session.evaluate(obs.as_slice())
}
