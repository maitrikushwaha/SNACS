import torch
import torch.nn.functional as F


EPS = 1e-6

DEVICE = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")


def graph_loss(pred, y_true=None, y_teacher=None, class_weight=None, teacher_weight=0.30, focal_gamma=None):
    pred = pred.view(-1).clamp(EPS, 1 - EPS)

    total_loss = 0.0

    if y_true is not None:
        y_true = y_true.view(-1).float()

        pred = torch.nan_to_num(
            pred,
            nan=0.5,
            posinf=1.0,
            neginf=0.0,
        )

        bce = F.binary_cross_entropy(pred, y_true, reduction="none")

        if class_weight is not None:
            weight = torch.where(y_true > 0.5, class_weight, 1.0)

            bce = bce * weight

        if focal_gamma is not None:
            pt = torch.where(y_true > 0.5, pred, 1 - pred)

            focal = (1 - pt).pow(focal_gamma)

            bce = bce * focal

        total_loss += bce.mean()

    if y_teacher is not None:
        y_teacher = y_teacher.view(-1).float()

        y_teacher = y_teacher.clamp(EPS, 1 - EPS)

        teacher_loss = F.mse_loss(pred, y_teacher)

        total_loss += teacher_weight * teacher_loss

    return total_loss


def node_loss(pred_node, y_node, pred_clean=None, confidence=None, clean_weight=0.5, focal_gamma=None, use_taint=True):
    if pred_node.dim() > 1:
        pred_node = pred_node.squeeze(-1)

    pred_node = pred_node.clamp(EPS, 1 - EPS)

    y_taint = y_node[:, 0].float()

    y_clean = y_node[:, 1].float()

    pred_node = torch.nan_to_num(
        pred_node,
        nan=0.5,
        posinf=1.0,
        neginf=0.0,
    )

    taint_loss = F.binary_cross_entropy(pred_node, y_taint, reduction="none")

    if focal_gamma is not None:
        pt = torch.where(y_taint > 0.5, pred_node, 1 - pred_node)

        focal = (1 - pt).pow(focal_gamma)

        taint_loss = taint_loss * focal

    if confidence is not None:
        confidence = confidence.float()

        taint_loss = taint_loss * confidence

    taint_loss = taint_loss.mean() if use_taint else torch.zeros((), device=pred_node.device)

    if pred_clean is None or clean_weight == 0:
        return taint_loss

    if pred_clean.dim() > 1:
        pred_clean = pred_clean.squeeze(-1)

    clean_loss = F.mse_loss(pred_clean, y_clean)

    return taint_loss + clean_weight * clean_loss


def edge_loss(edge_pred, edge_target, edge_mask=None, confidence=None):
    edge_pred = edge_pred.clamp(EPS, 1 - EPS)

    edge_target = edge_target.float()

    loss = F.mse_loss(edge_pred, edge_target, reduction="none")

    if edge_mask is not None:
        loss = loss * edge_mask.float()

    if confidence is not None:
        loss = loss * confidence.float()

    return loss.mean()


def masked_node_loss(
    model,
    embeddings,
    original_x,
    node_mask,
):
    if node_mask.sum() == 0:
        return torch.tensor(
            0.0,
            device=embeddings.device,
        )


    with torch.no_grad():
        target_embeddings = model.node_encoder(original_x)

    return F.mse_loss(
        embeddings[node_mask],
        target_embeddings[node_mask],
    )


def edge_reconstruction_loss(
    embeddings,
    positive_edges,
):
    if positive_edges.size(1) == 0:
        return torch.tensor(
            0.0,
            device=embeddings.device,
        )

    src = positive_edges[0]
    dst = positive_edges[1]

    pos_scores = (embeddings[src] * embeddings[dst]).sum(dim=-1)

    pos_labels = torch.ones_like(pos_scores)

    pos_loss = F.binary_cross_entropy_with_logits(
        pos_scores,
        pos_labels,
    )

    num_nodes = embeddings.size(0)
    num_neg = positive_edges.size(1)

    neg_src = torch.randint(
        0,
        num_nodes,
        (num_neg,),
        device=embeddings.device,
    )

    neg_dst = torch.randint(
        0,
        num_nodes,
        (num_neg,),
        device=embeddings.device,
    )

    neg_scores = (embeddings[neg_src] * embeddings[neg_dst]).sum(dim=-1)

    neg_labels = torch.zeros_like(neg_scores)

    neg_loss = F.binary_cross_entropy_with_logits(
        neg_scores,
        neg_labels,
    )

    return 0.5 * (pos_loss + neg_loss)


def edge_type_loss(edge_logits, edge_target, edge_mask=None):
    if edge_mask is not None:
        edge_logits = edge_logits[edge_mask]

        edge_target = edge_target[edge_mask]

    if edge_logits.numel() == 0:
        return torch.tensor(0.0, device=edge_logits.device)

    return F.cross_entropy(edge_logits, edge_target.long())


def trajectory_loss(hidden_states, traj_taint, traj_conf, traj_mask, model, temporal_decay=0.90, batch=None):
    steps = min(len(hidden_states), traj_taint.size(1))

    if steps == 0 or traj_taint.size(0) == 0:
        return torch.tensor(0.0, device=traj_taint.device)

    if batch is None:
        batch = torch.zeros(traj_taint.size(0), dtype=torch.long, device=traj_taint.device)

    num_graphs = int(batch.max().item()) + 1

    total_loss = torch.zeros(num_graphs, device=traj_taint.device)
    total_weight = torch.zeros(num_graphs, device=traj_taint.device)

    for t in range(steps):
        valid = traj_mask[:, t].float()

        y_taint = traj_taint[:, t].float().clamp(EPS, 1 - EPS)

        confidence = traj_conf[:, t].float()

        pred = model.get_node_risk(hidden_states[t]).clamp(EPS, 1 - EPS)

        err = (pred - y_taint).pow(2) * confidence * valid

        count = torch.zeros(num_graphs, device=err.device).index_add(0, batch, valid)

        loss = torch.zeros(num_graphs, device=err.device).index_add(0, batch, err) / count.clamp(min=1)

        weight = (temporal_decay**t) * (count > 0).float()

        total_loss = total_loss + weight * loss

        total_weight = total_weight + weight

    per_graph = total_loss / (total_weight + EPS)

    has_steps = total_weight > 0

    if not has_steps.any():
        return torch.tensor(0.0, device=traj_taint.device)

    return per_graph[has_steps].mean()


def sink_suppression_loss(node_prob, edge_index, edge_type, edge_type_mapping):
    if "sd" not in edge_type_mapping:
        return torch.tensor(0.0, device=node_prob.device)

    sd_idx = edge_type_mapping.index("sd")

    _, dst = edge_index

    mask = edge_type == sd_idx

    if mask.sum() == 0:
        return torch.tensor(0.0, device=node_prob.device)

    dst_nodes = dst[mask]

    risky = node_prob[dst_nodes]

    return risky.mean()


def entropy_regularization(node_prob, strength=1.0):
    node_prob = node_prob.clamp(EPS, 1 - EPS)

    entropy = -(node_prob * torch.log(node_prob) + (1 - node_prob) * torch.log(1 - node_prob))

    return strength * entropy.mean()


def consistency_loss(pred_a, pred_b):
    pred_a = pred_a.clamp(EPS, 1 - EPS)

    pred_b = pred_b.clamp(EPS, 1 - EPS)

    return F.mse_loss(pred_a, pred_b)

